"""Persistence for cameras, live incidents and the monitor leadership lease."""

import re
from datetime import datetime, timedelta
from typing import Any

from bson import ObjectId
from pymongo import DESCENDING, GEOSPHERE, IndexModel, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.modules.cameras.models import (
    CameraDocument,
    CameraStatus,
    IncidentDocument,
    IncidentStatus,
)
from app.repositories.base import BaseRepository

CAMERAS_COLLECTION = "cameras"
INCIDENTS_COLLECTION = "camera_incidents"
LEASES_COLLECTION = "service_leases"

CAMERA_INDEXES = [
    IndexModel([("owner_id", 1), ("created_at", DESCENDING)], name="ix_cameras_owner_created"),
    IndexModel([("monitoring_enabled", 1), ("created_at", 1)], name="ix_cameras_monitoring"),
    IndexModel([("location", GEOSPHERE)], name="geo_cameras_location"),
]
INCIDENT_INDEXES = [
    IndexModel([("owner_id", 1), ("detected_at", DESCENDING)], name="ix_incidents_owner_detected"),
    IndexModel([("camera_id", 1), ("detected_at", DESCENDING)], name="ix_incidents_camera"),
    IndexModel([("status", 1), ("detected_at", DESCENDING)], name="ix_incidents_status"),
    IndexModel([("detected_at", DESCENDING)], name="ix_incidents_detected"),
    IndexModel([("location", GEOSPHERE)], name="geo_incidents_location"),
]

# Never load snapshot bytes when listing.
NO_SNAPSHOT = {"snapshot": 0}


def _search(filters: MongoDocument, search: str | None) -> None:
    if search and search.strip():
        filters["name"] = {"$regex": re.escape(search.strip()), "$options": "i"}


class CameraRepository(BaseRepository[CameraDocument]):
    collection_name = CAMERAS_COLLECTION
    model = CameraDocument

    async def list_page(
        self, filters: MongoDocument, *, search: str | None, skip: int, limit: int
    ) -> tuple[list[CameraDocument], int]:
        query = dict(filters)
        _search(query, search)
        return await self.find_page(
            query, skip=skip, limit=limit, sort=[("created_at", DESCENDING), ("_id", DESCENDING)]
        )

    async def monitored(self) -> list[CameraDocument]:
        cursor = self.collection.find({"monitoring_enabled": True}).sort("created_at", 1)
        return [self.model.model_validate(doc) async for doc in cursor]

    async def set_status(
        self, camera_id: ObjectId, status: CameraStatus, message: str | None
    ) -> CameraDocument | None:
        """Update status; returns the camera only when the status actually changed."""
        previous = await self.collection.find_one_and_update(
            {"_id": camera_id},
            {
                "$set": {
                    "status": status.value,
                    "status_message": message,
                    "last_seen_at": utc_now(),
                    "updated_at": utc_now(),
                }
            },
            return_document=ReturnDocument.BEFORE,
        )
        if previous is None or previous.get("status") == status.value:
            return None
        return await self.get_by_id(camera_id)

    async def touch(self, camera_id: ObjectId) -> None:
        await self.collection.update_one({"_id": camera_id}, {"$set": {"last_seen_at": utc_now()}})

    async def record_incident(self, camera_id: ObjectId, at: datetime) -> None:
        await self.collection.update_one(
            {"_id": camera_id},
            {"$set": {"last_incident_at": at}, "$inc": {"incident_count": 1}},
        )

    async def counts(self, match: MongoDocument, *, stale_before: datetime) -> dict[str, Any]:
        def count_if(cond: MongoDocument) -> MongoDocument:
            return {"$sum": {"$cond": [cond, 1, 0]}}

        monitoring = {"$eq": ["$monitoring_enabled", True]}
        fresh_online = {
            "$and": [
                monitoring,
                {"$eq": ["$status", CameraStatus.ONLINE.value]},
                {"$gte": ["$last_seen_at", stale_before]},
            ]
        }
        cursor = await self.collection.aggregate(
            [
                {"$match": match},
                {
                    "$group": {
                        "_id": None,
                        "total": {"$sum": 1},
                        "monitoring": count_if(monitoring),
                        "online": count_if(fresh_online),
                        "error": count_if(
                            {
                                "$and": [
                                    monitoring,
                                    {
                                        "$in": [
                                            "$status",
                                            [
                                                CameraStatus.ERROR.value,
                                                CameraStatus.WAITING_MODEL.value,
                                            ],
                                        ]
                                    },
                                ]
                            }
                        ),
                        "owners": {"$addToSet": "$owner_id"},
                    }
                },
                {
                    "$set": {
                        "idle": {"$subtract": ["$total", "$monitoring"]},
                        "offline": {
                            "$subtract": [
                                "$monitoring",
                                {"$add": ["$online", "$error"]},
                            ]
                        },
                        "owners": {"$size": "$owners"},
                    }
                },
            ]
        )
        rows = await cursor.to_list(length=1)
        return rows[0] if rows else {}


class IncidentRepository(BaseRepository[IncidentDocument]):
    collection_name = INCIDENTS_COLLECTION
    model = IncidentDocument

    async def list_page(
        self, filters: MongoDocument, *, skip: int, limit: int
    ) -> tuple[list[IncidentDocument], int]:
        cursor = (
            self.collection.find(filters, NO_SNAPSHOT)
            .sort([("detected_at", DESCENDING), ("_id", DESCENDING)])
            .skip(skip)
            .limit(limit)
        )
        items = [self.model.model_validate(doc) async for doc in cursor]
        return items, await self.collection.count_documents(filters)

    async def get_without_snapshot(self, incident_id: ObjectId) -> IncidentDocument | None:
        return self._to_model(await self.collection.find_one({"_id": incident_id}, NO_SNAPSHOT))

    async def has_snapshot(self, incident_id: ObjectId) -> bool:
        return (
            await self.collection.count_documents(
                {"_id": incident_id, "snapshot": {"$type": "binData"}}, limit=1
            )
            > 0
        )

    async def snapshot(self, incident_id: ObjectId) -> tuple[ObjectId, bytes | None] | None:
        doc = await self.collection.find_one({"_id": incident_id}, {"owner_id": 1, "snapshot": 1})
        if doc is None:
            return None
        return doc["owner_id"], doc.get("snapshot")

    async def counts(self, match: MongoDocument, *, today_start: datetime) -> dict[str, Any]:
        cursor = await self.collection.aggregate(
            [
                {"$match": match},
                {
                    "$group": {
                        "_id": None,
                        "incidents_total": {"$sum": 1},
                        "incidents_open": {
                            "$sum": {
                                "$cond": [{"$eq": ["$status", IncidentStatus.OPEN.value]}, 1, 0]
                            }
                        },
                        "incidents_today": {
                            "$sum": {"$cond": [{"$gte": ["$detected_at", today_start]}, 1, 0]}
                        },
                    }
                },
            ]
        )
        rows = await cursor.to_list(length=1)
        return rows[0] if rows else {}


class LeaseRepository:
    """Single-holder lease so only one API process runs camera monitors."""

    def __init__(self, db: Any) -> None:
        self.collection = db[LEASES_COLLECTION]

    async def acquire(self, name: str, holder: str, ttl_seconds: float) -> bool:
        now = utc_now()
        try:
            await self.collection.find_one_and_update(
                {"_id": name, "$or": [{"expires_at": {"$lt": now}}, {"holder": holder}]},
                {"$set": {"holder": holder, "expires_at": now + timedelta(seconds=ttl_seconds)}},
                upsert=True,
            )
            return True
        except DuplicateKeyError:
            return False  # held by another live process

    async def release(self, name: str, holder: str) -> None:
        await self.collection.delete_one({"_id": name, "holder": holder})
