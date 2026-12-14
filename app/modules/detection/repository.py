"""Persistence for accident detection results."""

import re
from datetime import datetime
from typing import Any, Literal

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, GEOSPHERE, IndexModel, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.common.types import MongoDocument
from app.modules.detection.models import ACTIVE_STATUSES, DetectionDocument, DetectionStatus
from app.repositories.base import BaseRepository

DETECTIONS_COLLECTION = "accident_detections"
DETECTION_INDEXES = [
    IndexModel([("video_id", 1)], name="ux_detections_video", unique=True),
    IndexModel([("user_id", 1), ("created_at", DESCENDING)], name="ix_detections_user_created"),
    IndexModel([("created_at", DESCENDING)], name="ix_detections_created"),
    IndexModel(
        [("accident_detected", 1), ("created_at", DESCENDING)], name="ix_detections_accident"
    ),
    IndexModel([("location", GEOSPHERE)], name="geo_detections_location"),
]

# Joined into admin views. Only non-sensitive user fields are ever projected.
_JOIN_VIDEO_AND_USER: list[MongoDocument] = [
    {
        "$lookup": {
            "from": "videos",
            "localField": "video_id",
            "foreignField": "_id",
            "as": "video",
            "pipeline": [
                {
                    "$project": {
                        "filename": 1,
                        "url": 1,
                        "uploaded_at": 1,
                        "content_type": 1,
                        "size_bytes": 1,
                        "description": 1,
                    }
                }
            ],
        }
    },
    {
        "$lookup": {
            "from": "users",
            "localField": "user_id",
            "foreignField": "_id",
            "as": "user",
            "pipeline": [
                {
                    "$project": {
                        "full_name": 1,
                        "email": 1,
                        "phone": 1,
                        "role": 1,
                        "account_status": 1,
                    }
                }
            ],
        }
    },
    {"$set": {"video": {"$first": "$video"}, "user": {"$first": "$user"}}},
]

# Admin only: how many alerts (notifications) the detection produced and how many were read.
# Notifications store the detection id as a string in `data.detectionId`.
_JOIN_ALERTS: list[MongoDocument] = [
    {"$set": {"_detection_id_str": {"$toString": "$_id"}}},
    {
        "$lookup": {
            "from": "notifications",
            "localField": "_detection_id_str",
            "foreignField": "data.detectionId",
            "as": "alerts",
            "pipeline": [
                {
                    "$group": {
                        "_id": None,
                        "sent": {"$sum": 1},
                        "read": {"$sum": {"$cond": [{"$ne": ["$read_at", None]}, 1, 0]}},
                        "last_sent_at": {"$max": "$created_at"},
                    }
                }
            ],
        }
    },
    {"$set": {"alerts": {"$first": "$alerts"}}},
    {"$unset": "_detection_id_str"},
]

DetectionSort = Literal["newest", "oldest", "confidence"]


def _sort_stage(sort: DetectionSort) -> MongoDocument:
    if sort == "confidence":  # highest first; results without a score go last
        return {"confidence_score": DESCENDING, "created_at": DESCENDING, "_id": DESCENDING}
    direction = ASCENDING if sort == "oldest" else DESCENDING
    return {"created_at": direction, "_id": direction}


class DetectionRepository(BaseRepository[DetectionDocument]):
    collection_name = DETECTIONS_COLLECTION
    model = DetectionDocument

    async def get_for_video(self, video_id: ObjectId) -> DetectionDocument | None:
        return await self.find_one({"video_id": video_id})

    async def start_run(
        self, fresh: DetectionDocument, *, stale_before: datetime, force: bool = False
    ) -> tuple[DetectionDocument, DetectionDocument | None, bool]:
        """Atomically start a new pending run for the video, when allowed.

        A run may (re)start when the video has no result, the last run failed, an active run is
        stale, or `force` is set and the last run completed. Otherwise the stored result is kept
        (it is the permanent record) and returned with `started` False. The unique index on
        video_id makes concurrent requests safe: only one can create or reset the document.

        Returns (current, previous, started).
        """
        fields = fresh.to_document()
        fields.pop("_id")
        restartable: list[MongoDocument] = [
            {"detection_status": DetectionStatus.FAILED.value},
            {
                "detection_status": {"$in": [s.value for s in ACTIVE_STATUSES]},
                "updated_at": {"$lt": stale_before},
            },
        ]
        if force:
            restartable.append({"detection_status": DetectionStatus.COMPLETED.value})
        query: MongoDocument = {"video_id": fresh.video_id, "$or": restartable}
        try:
            previous_raw = await self.collection.find_one_and_update(
                query,
                {"$set": fields, "$setOnInsert": {"_id": fresh.id}},
                upsert=True,
                return_document=ReturnDocument.BEFORE,
            )
        except DuplicateKeyError:
            existing = await self.get_for_video(fresh.video_id)
            if existing is None:  # deleted in between; extremely unlikely
                raise
            return existing, None, False
        current = await self.get_for_video(fresh.video_id)
        assert current is not None
        return current, self._to_model(previous_raw), True

    async def update_run(
        self, detection_id: ObjectId, run_id: str, fields: MongoDocument
    ) -> DetectionDocument | None:
        """Update the document only while `run_id` still owns it (None if superseded)."""
        return await self.update_fields(detection_id, fields, extra_filter={"run_id": run_id})

    # ------------------------------------------------------------------ admin queries

    @staticmethod
    def build_filters(
        *,
        status: DetectionStatus | None = None,
        statuses: list[DetectionStatus] | None = None,
        accident_detected: bool | None = None,
        user_id: ObjectId | None = None,
        video_id: ObjectId | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
    ) -> MongoDocument:
        filters: MongoDocument = {}
        if status is not None:
            filters["detection_status"] = status.value
        elif statuses:
            filters["detection_status"] = {"$in": [s.value for s in statuses]}
        if accident_detected is not None:
            filters["accident_detected"] = accident_detected
        if user_id is not None:
            filters["user_id"] = user_id
        if video_id is not None:
            filters["video_id"] = video_id
        created_at: dict[str, datetime] = {}
        if from_date is not None:
            created_at["$gte"] = from_date
        if to_date is not None:
            created_at["$lte"] = to_date
        if created_at:
            filters["created_at"] = created_at
        return filters

    async def list_with_details(
        self,
        filters: MongoDocument,
        *,
        skip: int,
        limit: int,
        newest_first: bool = True,
        sort: DetectionSort | None = None,
        with_alerts: bool = False,
    ) -> tuple[list[MongoDocument], int]:
        """One page of results joined with their video and owner, plus the total count.

        `sort` ("newest", "oldest", "confidence") overrides `newest_first` when given.
        `with_alerts` also joins notification counts (admin views only).
        """
        joins = [*_JOIN_VIDEO_AND_USER, *(_JOIN_ALERTS if with_alerts else [])]
        pipeline: list[MongoDocument] = [
            {"$match": filters},
            {"$sort": _sort_stage(sort or ("newest" if newest_first else "oldest"))},
            {
                "$facet": {
                    "items": [{"$skip": skip}, {"$limit": limit}, *joins],
                    "total": [{"$count": "count"}],
                }
            },
        ]
        cursor = await self.collection.aggregate(pipeline)
        page = (await cursor.to_list(length=1))[0]
        total = page["total"][0]["count"] if page["total"] else 0
        return page["items"], total

    async def get_with_details(
        self, detection_id: ObjectId, *, with_alerts: bool = False
    ) -> MongoDocument | None:
        joins = [*_JOIN_VIDEO_AND_USER, *(_JOIN_ALERTS if with_alerts else [])]
        cursor = await self.collection.aggregate([{"$match": {"_id": detection_id}}, *joins])
        found = await cursor.to_list(length=1)
        return found[0] if found else None

    async def search_filter(self, search: str) -> MongoDocument:
        """Match detections by id, or by video filename / uploader name, email or phone."""
        pattern = {"$regex": re.escape(search.strip()), "$options": "i"}
        user_ids = await self.db["users"].distinct(
            "_id", {"$or": [{"full_name": pattern}, {"email": pattern}, {"phone": pattern}]}
        )
        video_ids = await self.db["videos"].distinct("_id", {"filename": pattern})
        clauses: list[MongoDocument] = [
            {"user_id": {"$in": user_ids}},
            {"video_id": {"$in": video_ids}},
        ]
        if ObjectId.is_valid(search.strip()):
            exact = ObjectId(search.strip())
            clauses += [{"_id": exact}, {"video_id": exact}, {"user_id": exact}]
        return {"$or": clauses}

    async def accident_points(self, filters: MongoDocument, *, limit: int) -> list[MongoDocument]:
        """Detected accidents that have a location, newest first, for the map."""
        query = {**filters, "accident_detected": True, "location": {"$type": "object"}}
        cursor = await self.collection.aggregate(
            [
                {"$match": query},
                {"$sort": {"created_at": DESCENDING}},
                {"$limit": limit},
                *_JOIN_VIDEO_AND_USER,
            ]
        )
        return await cursor.to_list(length=limit)

    async def stats(self, filters: MongoDocument) -> dict[str, Any]:
        def count_if(condition: MongoDocument) -> MongoDocument:
            return {"$sum": {"$cond": [condition, 1, 0]}}

        def status_is(status: DetectionStatus) -> MongoDocument:
            return count_if({"$eq": ["$detection_status", status.value]})

        cursor = await self.collection.aggregate(
            [
                {"$match": filters},
                {
                    "$group": {
                        "_id": None,
                        "total": {"$sum": 1},
                        "pending": status_is(DetectionStatus.PENDING),
                        "processing": status_is(DetectionStatus.PROCESSING),
                        "completed": status_is(DetectionStatus.COMPLETED),
                        "failed": status_is(DetectionStatus.FAILED),
                        "accidents": count_if({"$eq": ["$accident_detected", True]}),
                        "no_accidents": count_if({"$eq": ["$accident_detected", False]}),
                        "users": {"$addToSet": "$user_id"},
                    }
                },
                {"$set": {"users": {"$size": "$users"}}},
            ]
        )
        rows = await cursor.to_list(length=1)
        return rows[0] if rows else {}

    # ------------------------------------------------------------------ dashboards

    async def summary(self, match: MongoDocument) -> dict[str, Any]:
        """Counts and highlights over the matching results (one user's, or all with {})."""

        def count_if(condition: MongoDocument) -> MongoDocument:
            return {"$sum": {"$cond": [condition, 1, 0]}}

        def status_is(status: DetectionStatus) -> MongoDocument:
            return count_if({"$eq": ["$detection_status", status.value]})

        accident = {"$eq": ["$accident_detected", True]}
        cursor = await self.collection.aggregate(
            [
                {"$match": match},
                {
                    "$group": {
                        "_id": None,
                        "total_checks": {"$sum": 1},
                        "pending": status_is(DetectionStatus.PENDING),
                        "processing": status_is(DetectionStatus.PROCESSING),
                        "completed": status_is(DetectionStatus.COMPLETED),
                        "failed": status_is(DetectionStatus.FAILED),
                        "accidents_detected": count_if(accident),
                        "no_accidents": count_if({"$eq": ["$accident_detected", False]}),
                        "accident_events": {
                            "$sum": {"$size": {"$ifNull": ["$accident_timestamps", []]}}
                        },
                        "highest_confidence": {
                            "$max": {"$cond": [accident, "$confidence_score", None]}
                        },
                        "last_completed_at": {"$max": "$completed_at"},
                        "users": {"$addToSet": "$user_id"},
                        "users_with_accidents": {
                            "$addToSet": {"$cond": [accident, "$user_id", "$$REMOVE"]}
                        },
                    }
                },
                {
                    "$set": {
                        "ongoing": {"$add": ["$pending", "$processing"]},
                        "users": {"$size": "$users"},
                        "users_with_accidents": {"$size": "$users_with_accidents"},
                    }
                },
            ]
        )
        rows = await cursor.to_list(length=1)
        return rows[0] if rows else {}

    async def count_unchecked_videos(self, owner_id: ObjectId | None = None) -> int:
        """Videos (one owner's, or all) that have never been checked."""
        cursor = await self.db["videos"].aggregate(
            [
                {"$match": {"owner_id": owner_id} if owner_id is not None else {}},
                {
                    "$lookup": {
                        "from": DETECTIONS_COLLECTION,
                        "localField": "_id",
                        "foreignField": "video_id",
                        "as": "detection",
                        "pipeline": [{"$project": {"_id": 1}}, {"$limit": 1}],
                    }
                },
                {"$match": {"detection": {"$size": 0}}},
                {"$count": "count"},
            ]
        )
        rows = await cursor.to_list(length=1)
        return int(rows[0]["count"]) if rows else 0

    async def daily_activity(
        self, match: MongoDocument, *, since: datetime, timezone: str
    ) -> list[MongoDocument]:
        """Checks, accidents and failures per local calendar day since `since`."""
        cursor = await self.collection.aggregate(
            [
                {"$match": {**match, "created_at": {"$gte": since}}},
                {
                    "$group": {
                        "_id": {
                            "$dateToString": {
                                "format": "%Y-%m-%d",
                                "date": "$created_at",
                                "timezone": timezone,
                            }
                        },
                        "checks": {"$sum": 1},
                        "accidents": {
                            "$sum": {"$cond": [{"$eq": ["$accident_detected", True]}, 1, 0]}
                        },
                        "failed": {
                            "$sum": {
                                "$cond": [
                                    {"$eq": ["$detection_status", DetectionStatus.FAILED.value]},
                                    1,
                                    0,
                                ]
                            }
                        },
                    }
                },
            ]
        )
        return await cursor.to_list(length=None)

    async def top_reporters(self, *, limit: int) -> list[MongoDocument]:
        """Users with the most detected accidents (then most checks)."""
        cursor = await self.collection.aggregate(
            [
                {
                    "$group": {
                        "_id": "$user_id",
                        "checks": {"$sum": 1},
                        "accidents": {
                            "$sum": {"$cond": [{"$eq": ["$accident_detected", True]}, 1, 0]}
                        },
                        "last_check_at": {"$max": "$created_at"},
                    }
                },
                {"$sort": {"accidents": -1, "checks": -1, "_id": 1}},
                {"$limit": limit},
                {
                    "$lookup": {
                        "from": "users",
                        "localField": "_id",
                        "foreignField": "_id",
                        "as": "user",
                        "pipeline": [{"$project": {"full_name": 1, "email": 1}}],
                    }
                },
                {"$set": {"user": {"$first": "$user"}}},
            ]
        )
        return await cursor.to_list(length=limit)

    async def located_accidents(
        self, filters: MongoDocument, *, limit: int
    ) -> tuple[list[MongoDocument], int]:
        """Detected accidents with coordinates, newest first, with only map-safe fields.

        No join with users or videos: the result is shown to every user.
        """
        query = {**filters, "accident_detected": True, "location": {"$type": "object"}}
        cursor = (
            self.collection.find(
                query,
                {
                    "user_id": 1,
                    "video_id": 1,
                    "location": 1,
                    "location_name": 1,
                    "location_source": 1,
                    "confidence_score": 1,
                    "accident_timestamps": 1,
                    "completed_at": 1,
                    "created_at": 1,
                },
            )
            .sort([("created_at", DESCENDING), ("_id", DESCENDING)])
            .limit(limit)
        )
        items = await cursor.to_list(length=limit)
        total = await self.collection.count_documents(query)
        return items, total
