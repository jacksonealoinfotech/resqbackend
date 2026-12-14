"""Camera and live-incident documents."""

from datetime import datetime
from enum import StrEnum

from bson import ObjectId

from app.modules.detection.models import GeoPoint
from app.repositories.base import TimestampedDocumentModel


class CameraStatus(StrEnum):
    IDLE = "idle"  # monitoring switched off
    CONNECTING = "connecting"
    ONLINE = "online"  # frames arriving and being analysed
    OFFLINE = "offline"  # stream unreachable or lost; retrying
    ERROR = "error"  # cannot be monitored (bad source, capacity, model failure)
    WAITING_MODEL = "waiting_model"  # monitoring on, but no accident model installed


class CameraDocument(TimestampedDocumentModel):
    owner_id: ObjectId
    linked_by: ObjectId  # owner, or the admin who linked it for them
    name: str
    stream_url: str  # may contain credentials: never returned unmasked
    location: GeoPoint | None = None
    location_name: str | None = None
    monitoring_enabled: bool = True
    # Bumped when the stream URL changes so the running monitor restarts with the new source.
    config_version: int = 1

    status: CameraStatus = CameraStatus.IDLE
    status_message: str | None = None
    last_seen_at: datetime | None = None  # last frame analysed (monitor heartbeat)
    last_incident_at: datetime | None = None
    incident_count: int = 0


class IncidentStatus(StrEnum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"
    FALSE_ALARM = "false_alarm"


class IncidentLocationSource(StrEnum):
    CAMERA = "camera"  # the camera's configured coordinates
    DEFAULT = "default"  # DEFAULT_ACCIDENT_* fallback (camera has no coordinates)


class IncidentDocument(TimestampedDocumentModel):
    camera_id: ObjectId
    owner_id: ObjectId
    camera_name: str  # kept so history stays readable after the camera is unlinked
    detected_at: datetime
    confidence: float
    frame_hits: int
    window_seconds: float
    location: GeoPoint
    location_name: str | None = None
    location_source: IncidentLocationSource
    snapshot: bytes | None = None  # annotated JPEG of the strongest frame (served separately)
    model_name: str | None = None

    status: IncidentStatus = IncidentStatus.OPEN
    status_note: str | None = None
    status_updated_by: ObjectId | None = None
    status_updated_at: datetime | None = None
