"""Persistence for notifications."""

from datetime import timedelta

from bson import ObjectId
from pymongo import DESCENDING, IndexModel

from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.modules.notifications.models import NotificationDocument
from app.repositories.base import BaseRepository

NOTIFICATIONS_COLLECTION = "notifications"
NOTIFICATION_RETENTION_DAYS = 90
NOTIFICATION_INDEXES = [
    IndexModel([("user_id", 1), ("created_at", DESCENDING)], name="ix_notifications_user_created"),
    IndexModel([("user_id", 1), ("read_at", 1)], name="ix_notifications_user_unread"),
    # Alert counts per detection on the admin detection list.
    IndexModel(
        [("data.detectionId", 1)],
        name="ix_notifications_detection",
        partialFilterExpression={"data.detectionId": {"$exists": True}},
    ),
    # Old notifications expire automatically.
    IndexModel(
        [("created_at", 1)],
        name="ttl_notifications_created",
        expireAfterSeconds=int(timedelta(days=NOTIFICATION_RETENTION_DAYS).total_seconds()),
    ),
]


class NotificationRepository(BaseRepository[NotificationDocument]):
    collection_name = NOTIFICATIONS_COLLECTION
    model = NotificationDocument

    async def insert_many(self, documents: list[NotificationDocument]) -> None:
        if documents:
            await self.collection.insert_many([d.to_document() for d in documents])

    async def list_for_user(
        self, user_id: ObjectId, *, unread_only: bool, skip: int, limit: int
    ) -> tuple[list[NotificationDocument], int]:
        filters: MongoDocument = {"user_id": user_id}
        if unread_only:
            filters["read_at"] = None
        return await self.find_page(
            filters, skip=skip, limit=limit, sort=[("created_at", DESCENDING), ("_id", DESCENDING)]
        )

    async def unread_count(self, user_id: ObjectId) -> int:
        return await self.collection.count_documents({"user_id": user_id, "read_at": None})

    async def mark_read(
        self, user_id: ObjectId, notification_id: ObjectId
    ) -> NotificationDocument | None:
        await self.collection.update_one(
            {"_id": notification_id, "user_id": user_id, "read_at": None},
            {"$set": {"read_at": utc_now(), "updated_at": utc_now()}},
        )
        return await self.find_one({"_id": notification_id, "user_id": user_id})

    async def mark_all_read(self, user_id: ObjectId) -> int:
        result = await self.collection.update_many(
            {"user_id": user_id, "read_at": None},
            {"$set": {"read_at": utc_now(), "updated_at": utc_now()}},
        )
        return result.modified_count

    async def delete_for_user(self, user_id: ObjectId, notification_id: ObjectId) -> bool:
        result = await self.collection.delete_one({"_id": notification_id, "user_id": user_id})
        return result.deleted_count == 1
