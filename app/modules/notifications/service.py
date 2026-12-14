"""Create notifications for an event's recipients and push them live."""

from collections.abc import Iterable
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, UserRole
from app.common.types import MongoDocument
from app.common.validators import parse_object_id
from app.core.exceptions import ResourceNotFoundError
from app.core.logging import get_logger
from app.core.pagination import PaginatedResponse, PaginationParams
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.notifications.models import (
    NotificationDocument,
    NotificationSeverity,
    NotificationType,
)
from app.modules.notifications.repository import NotificationRepository
from app.modules.notifications.schemas import NotificationResponse

logger = get_logger("notifications")


class NotificationService:
    def __init__(self, db: AsyncDatabase[MongoDocument]) -> None:
        self.db = db
        self.notifications = NotificationRepository(db)

    async def active_admin_ids(self) -> list[ObjectId]:
        cursor = self.db["users"].find(
            {"role": UserRole.ADMIN.value, "account_status": AccountStatus.ACTIVE.value},
            {"_id": 1},
        )
        return [doc["_id"] async for doc in cursor]

    async def notify_owner_and_admins(
        self,
        owner_id: ObjectId,
        *,
        kind: NotificationType,
        title: str,
        message: str,
        data: dict[str, Any],
        severity: NotificationSeverity = NotificationSeverity.CRITICAL,
    ) -> list[NotificationDocument]:
        """Store one notification per recipient (owner + every active admin) and push each.

        Never raises: alerting must not break the detection pipeline that calls it.
        """
        try:
            recipients = _unique([owner_id, *(await self.active_admin_ids())])
            docs = [
                NotificationDocument(
                    user_id=recipient,
                    type=kind,
                    severity=severity,
                    title=title,
                    message=message,
                    data=data,
                )
                for recipient in recipients
            ]
            await self.notifications.insert_many(docs)
            for doc in docs:
                payload = NotificationResponse.from_document(doc).model_dump(
                    mode="json", by_alias=True
                )
                await publish_event(
                    RealtimeEvent.NOTIFICATION_CREATED,
                    doc.id,
                    payload,
                    admins=False,  # each admin gets their own copy on their user id
                    users=[doc.user_id],
                )
            logger.info("notifications_created", kind=kind.value, recipients=len(docs))
            return docs
        except Exception as err:
            logger.exception("notifications_failed", kind=kind.value, error=type(err).__name__)
            return []

    # ------------------------------------------------------------------ recipient API

    async def list_mine(
        self, user_id: ObjectId, pagination: PaginationParams, *, unread_only: bool
    ) -> PaginatedResponse[NotificationResponse]:
        items, total = await self.notifications.list_for_user(
            user_id, unread_only=unread_only, skip=pagination.offset, limit=pagination.limit
        )
        return PaginatedResponse.create(
            [NotificationResponse.from_document(n) for n in items], total, pagination
        )

    async def unread_count(self, user_id: ObjectId) -> int:
        return await self.notifications.unread_count(user_id)

    async def mark_read(self, user_id: ObjectId, notification_id: str) -> NotificationResponse:
        object_id = parse_object_id(notification_id)
        doc = await self.notifications.mark_read(user_id, object_id) if object_id else None
        if doc is None:
            raise ResourceNotFoundError(resource="Notification", identifier=notification_id)
        return NotificationResponse.from_document(doc)

    async def mark_all_read(self, user_id: ObjectId) -> int:
        return await self.notifications.mark_all_read(user_id)

    async def delete(self, user_id: ObjectId, notification_id: str) -> None:
        object_id = parse_object_id(notification_id)
        if not object_id or not await self.notifications.delete_for_user(user_id, object_id):
            raise ResourceNotFoundError(resource="Notification", identifier=notification_id)


def _unique(ids: Iterable[ObjectId]) -> list[ObjectId]:
    seen: dict[ObjectId, None] = {}
    for item in ids:
        seen.setdefault(item, None)
    return list(seen)
