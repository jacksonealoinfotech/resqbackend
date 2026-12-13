"""Persistence for video metadata."""

import re
from datetime import datetime

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel

from app.common.types import MongoDocument
from app.modules.videos.models import VideoDocument
from app.repositories.base import BaseRepository

VIDEOS_COLLECTION = "videos"
VIDEO_INDEXES = [
    IndexModel([("owner_id", 1), ("created_at", DESCENDING)], name="ix_videos_owner_created"),
    IndexModel([("created_at", DESCENDING)], name="ix_videos_created"),
]


class VideoRepository(BaseRepository[VideoDocument]):
    collection_name = VIDEOS_COLLECTION
    model = VideoDocument

    async def list_for_owner(
        self,
        owner_id: ObjectId,
        *,
        skip: int,
        limit: int,
        from_date: datetime | None,
        to_date: datetime | None,
        sort_order: str,
    ) -> tuple[list[VideoDocument], int]:
        return await self._list(
            {"owner_id": owner_id},
            skip=skip,
            limit=limit,
            from_date=from_date,
            to_date=to_date,
            sort_order=sort_order,
        )

    async def list_all(
        self,
        *,
        skip: int,
        limit: int,
        owner_ids: list[ObjectId] | None,
        from_date: datetime | None,
        to_date: datetime | None,
        sort_order: str,
    ) -> tuple[list[VideoDocument], int]:
        return await self._list(
            {"owner_id": {"$in": owner_ids}} if owner_ids else {},
            skip=skip,
            limit=limit,
            from_date=from_date,
            to_date=to_date,
            sort_order=sort_order,
        )

    async def list_video_owners(
        self, *, skip: int, limit: int, search: str | None
    ) -> tuple[list[MongoDocument], int]:
        pipeline: list[MongoDocument] = [
            {"$group": {"_id": "$owner_id", "video_count": {"$sum": 1}}},
            {
                "$lookup": {
                    "from": "users",
                    "localField": "_id",
                    "foreignField": "_id",
                    "as": "owner",
                }
            },
            {"$unwind": "$owner"},
        ]
        if search:
            escaped = re.escape(search.strip())
            pipeline.append(
                {
                    "$match": {
                        "$or": [
                            {"owner.full_name": {"$regex": escaped, "$options": "i"}},
                            {"owner.email": {"$regex": escaped, "$options": "i"}},
                        ]
                    }
                }
            )
        pipeline.extend(
            [
                {
                    "$project": {
                        "_id": 0,
                        "user_id": {"$toString": "$_id"},
                        "full_name": "$owner.full_name",
                        "email": "$owner.email",
                        "video_count": 1,
                    }
                },
                {"$sort": {"full_name": 1, "user_id": 1}},
                {
                    "$facet": {
                        "items": [{"$skip": skip}, {"$limit": limit}],
                        "total": [{"$count": "count"}],
                    }
                },
            ]
        )
        cursor = await self.collection.aggregate(pipeline)
        result = await cursor.to_list(length=1)
        if not result:
            return [], 0
        page = result[0]
        total = page["total"][0]["count"] if page["total"] else 0
        return page["items"], total

    async def _list(
        self,
        filters: MongoDocument,
        *,
        skip: int,
        limit: int,
        from_date: datetime | None,
        to_date: datetime | None,
        sort_order: str,
    ) -> tuple[list[VideoDocument], int]:
        created_at: dict[str, datetime] = {}
        if from_date is not None:
            created_at["$gte"] = from_date
        if to_date is not None:
            created_at["$lte"] = to_date
        if created_at:
            filters["created_at"] = created_at
        direction = ASCENDING if sort_order == "oldest" else DESCENDING
        return await self.find_page(
            filters,
            skip=skip,
            limit=limit,
            sort=[("created_at", direction), ("_id", direction)],
        )
