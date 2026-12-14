"""Camera and incident API schemas (camelCase on the wire)."""

from datetime import datetime, timedelta
from typing import Any

from pydantic import Field, field_validator, model_validator

from app.common.schemas import BaseSchema, RequestSchema
from app.common.utils import utc_now
from app.modules.cameras.models import (
    CameraDocument,
    CameraStatus,
    IncidentDocument,
    IncidentLocationSource,
    IncidentStatus,
)
from app.modules.cameras.streams import mask_stream_url, validate_stream_url

# A camera reported online whose monitor has not checked in for this long is shown as offline.
STALE_AFTER = timedelta(seconds=45)


class _LocationFields(RequestSchema):
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    location_name: str | None = Field(default=None, min_length=2, max_length=200)

    @model_validator(mode="after")
    def _pair(self) -> "_LocationFields":
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Provide both latitude and longitude, or neither.")
        return self


class CameraCreateRequest(_LocationFields):
    name: str = Field(min_length=2, max_length=80)
    stream_url: str = Field(min_length=3, max_length=2048)
    monitoring_enabled: bool = True

    @field_validator("stream_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_stream_url(value)


class AdminCameraCreateRequest(CameraCreateRequest):
    owner_id: str | None = Field(
        default=None, description="Account the camera belongs to (default: the admin)"
    )


class CameraUpdateRequest(_LocationFields):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    stream_url: str | None = Field(default=None, min_length=3, max_length=2048)
    monitoring_enabled: bool | None = None
    clear_location: bool = False

    @field_validator("stream_url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        return validate_stream_url(value) if value is not None else None


class CameraTestRequest(RequestSchema):
    stream_url: str = Field(min_length=3, max_length=2048)

    @field_validator("stream_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_stream_url(value)


class CameraTestResponse(BaseSchema):
    reachable: bool
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    latency_ms: int | None = None
    error: str | None = None


class OwnerSummary(BaseSchema):
    id: str
    full_name: str | None = None
    email: str | None = None


class CameraLocation(BaseSchema):
    latitude: float
    longitude: float
    name: str | None


def effective_status(camera: CameraDocument) -> tuple[CameraStatus, str | None]:
    if not camera.monitoring_enabled:
        return CameraStatus.IDLE, None
    if camera.status == CameraStatus.ONLINE and (
        camera.last_seen_at is None or utc_now() - camera.last_seen_at > STALE_AFTER
    ):
        return CameraStatus.OFFLINE, "No recent frames from the monitor."
    if camera.status == CameraStatus.IDLE:
        return CameraStatus.CONNECTING, "Waiting for the monitor to start."
    return camera.status, camera.status_message


class CameraResponse(BaseSchema):
    id: str
    owner_id: str
    owner: OwnerSummary | None = None  # admin views only
    linked_by: str
    name: str
    stream_url: str  # credentials masked
    location: CameraLocation | None
    monitoring_enabled: bool
    status: CameraStatus
    status_message: str | None
    last_seen_at: datetime | None
    last_incident_at: datetime | None
    incident_count: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_document(
        cls, camera: CameraDocument, owner: dict[str, Any] | None = None
    ) -> "CameraResponse":
        status, message = effective_status(camera)
        return cls(
            id=camera.id_str,
            owner_id=str(camera.owner_id),
            owner=_owner(owner),
            linked_by=str(camera.linked_by),
            name=camera.name,
            stream_url=mask_stream_url(camera.stream_url),
            location=(
                CameraLocation(
                    latitude=camera.location.latitude,
                    longitude=camera.location.longitude,
                    name=camera.location_name,
                )
                if camera.location
                else None
            ),
            monitoring_enabled=camera.monitoring_enabled,
            status=status,
            status_message=message,
            last_seen_at=camera.last_seen_at,
            last_incident_at=camera.last_incident_at,
            incident_count=camera.incident_count,
            created_at=camera.created_at,
            updated_at=camera.updated_at,
        )


class CameraSummaryResponse(BaseSchema):
    total: int = 0  # linked cameras
    monitoring: int = 0
    online: int = 0
    offline: int = 0
    error: int = 0
    idle: int = 0
    owners: int = 0
    incidents_total: int = 0
    incidents_open: int = 0
    incidents_today: int = 0
    monitoring_available: bool = True  # false when no accident model is installed


class IncidentLocation(BaseSchema):
    latitude: float
    longitude: float
    name: str | None
    source: IncidentLocationSource


class IncidentResponse(BaseSchema):
    id: str
    camera_id: str
    camera_name: str
    owner_id: str
    owner: OwnerSummary | None = None
    detected_at: datetime
    confidence: float
    frame_hits: int
    window_seconds: float
    location: IncidentLocation
    snapshot_path: str  # GET it with the Authorization header (fetch as a blob)
    model_name: str | None
    status: IncidentStatus
    status_note: str | None
    status_updated_at: datetime | None
    status_updated_by: str | None

    @classmethod
    def from_document(
        cls, incident: IncidentDocument, owner: dict[str, Any] | None = None, *, admin: bool = False
    ) -> "IncidentResponse":
        prefix = "/api/v1/admin/cameras" if admin else "/api/v1/cameras"
        return cls(
            id=incident.id_str,
            camera_id=str(incident.camera_id),
            camera_name=incident.camera_name,
            owner_id=str(incident.owner_id),
            owner=_owner(owner),
            detected_at=incident.detected_at,
            confidence=incident.confidence,
            frame_hits=incident.frame_hits,
            window_seconds=incident.window_seconds,
            location=IncidentLocation(
                latitude=incident.location.latitude,
                longitude=incident.location.longitude,
                name=incident.location_name,
                source=incident.location_source,
            ),
            snapshot_path=f"{prefix}/incidents/{incident.id_str}/snapshot",
            model_name=incident.model_name,
            status=incident.status,
            status_note=incident.status_note,
            status_updated_at=incident.status_updated_at,
            status_updated_by=(
                str(incident.status_updated_by) if incident.status_updated_by else None
            ),
        )


class IncidentUpdateRequest(RequestSchema):
    status: IncidentStatus
    note: str | None = Field(default=None, max_length=500)


def _owner(raw: dict[str, Any] | None) -> OwnerSummary | None:
    if not raw:
        return None
    return OwnerSummary(id=str(raw["_id"]), full_name=raw.get("full_name"), email=raw.get("email"))
