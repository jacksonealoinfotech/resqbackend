"""Notification API schemas."""

from datetime import datetime
from typing import Any

from app.common.schemas import BaseSchema
from app.modules.notifications.models import (
    NotificationDocument,
    NotificationSeverity,
    NotificationType,
)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    return str(value)  # ObjectId and similar


class NotificationResponse(BaseSchema):
    id: str
    type: NotificationType
    severity: NotificationSeverity
    title: str
    message: str
    data: dict[str, Any]
    is_read: bool
    read_at: datetime | None
    created_at: datetime

    @classmethod
    def from_document(cls, doc: NotificationDocument) -> "NotificationResponse":
        return cls(
            id=doc.id_str,
            type=doc.type,
            severity=doc.severity,
            title=doc.title,
            message=doc.message,
            data=_jsonable(doc.data),
            is_read=doc.read_at is not None,
            read_at=doc.read_at,
            created_at=doc.created_at,
        )


class UnreadCountResponse(BaseSchema):
    unread: int
