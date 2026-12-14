"""Notification documents (`notifications` collection): one document per recipient."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.repositories.base import TimestampedDocumentModel


class NotificationType(StrEnum):
    CAMERA_ACCIDENT = "camera_accident"  # live camera incident
    VIDEO_ACCIDENT = "video_accident"  # accident found in an uploaded video


class NotificationSeverity(StrEnum):
    INFO = "info"
    CRITICAL = "critical"


class NotificationDocument(TimestampedDocumentModel):
    user_id: ObjectId  # recipient
    type: NotificationType
    severity: NotificationSeverity = NotificationSeverity.CRITICAL
    title: str
    message: str
    # Ids the frontend needs to open the related page (cameraId, incidentId, videoId, ...).
    data: dict[str, Any] = Field(default_factory=dict)
    read_at: datetime | None = None
