"""Accident detection API schemas (camelCase on the wire, like the videos module)."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.core.pagination import PaginatedResponse
from app.modules.detection.models import DetectionDocument, DetectionStatus, LocationSource


class _CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AccidentTimestampResponse(_CamelModel):
    start_seconds: float
    end_seconds: float
    peak_seconds: float
    confidence: float
    frame_hits: int


class LocationResponse(_CamelModel):
    latitude: float
    longitude: float
    name: str | None
    source: LocationSource | None

    @classmethod
    def from_document(cls, doc: DetectionDocument) -> "LocationResponse | None":
        if doc.location is None:
            return None
        return cls(
            latitude=doc.location.latitude,
            longitude=doc.location.longitude,
            name=doc.location_name,
            source=doc.location_source,
        )


class DetectionResultResponse(_CamelModel):
    id: str
    video_id: str
    user_id: str
    detection_status: DetectionStatus
    progress: float
    accident_detected: bool | None
    confidence_score: float | None
    accident_timestamps: list[AccidentTimestampResponse]
    processed_video_path: str | None
    location: LocationResponse | None
    error_message: str | None
    warnings: list[str]
    model_name: str | None
    confidence_threshold: float | None
    sample_fps: float | None
    video_duration_seconds: float | None
    frames_analyzed: int | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None

    @classmethod
    def from_document(cls, doc: DetectionDocument) -> "DetectionResultResponse":
        return cls(
            id=doc.id_str,
            video_id=str(doc.video_id),
            user_id=str(doc.user_id),
            detection_status=doc.detection_status,
            progress=round(doc.progress, 3),
            accident_detected=doc.accident_detected,
            confidence_score=doc.confidence_score,
            accident_timestamps=[
                AccidentTimestampResponse.model_validate(t.model_dump())
                for t in doc.accident_timestamps
            ],
            processed_video_path=doc.processed_video_path,
            location=LocationResponse.from_document(doc),
            error_message=doc.error_message,
            warnings=doc.warnings,
            model_name=doc.model_name,
            confidence_threshold=doc.confidence_threshold,
            sample_fps=doc.sample_fps,
            video_duration_seconds=doc.video_duration_seconds,
            frames_analyzed=doc.frames_analyzed,
            created_at=doc.created_at,
            started_at=doc.started_at,
            completed_at=doc.completed_at,
        )


# ---------------------------------------------------------------------- admin dashboard


class VideoSummary(_CamelModel):
    id: str
    filename: str | None
    url: str | None
    uploaded_at: datetime | None
    content_type: str | None = None
    size_bytes: int | None = None
    description: str | None = None


class UserSummary(_CamelModel):
    id: str
    full_name: str | None
    email: str | None
    phone: str | None
    role: str | None = None
    account_status: str | None = None


class AlertSummary(_CamelModel):
    """Notifications sent for an accident (owner + every active admin)."""

    sent: int = 0
    read: int = 0
    last_sent_at: datetime | None = None


def _video_summary(raw: Any) -> VideoSummary | None:
    if not raw:
        return None  # video deleted after detection
    return VideoSummary(
        id=str(raw["_id"]),
        filename=raw.get("filename"),
        url=raw.get("url"),
        uploaded_at=raw.get("uploaded_at"),
        content_type=raw.get("content_type"),
        size_bytes=raw.get("size_bytes"),
        description=raw.get("description"),
    )


def _user_summary(raw: Any) -> UserSummary | None:
    if not raw:
        return None
    return UserSummary(
        id=str(raw["_id"]),
        full_name=raw.get("full_name"),
        email=raw.get("email"),
        phone=raw.get("phone"),
        role=raw.get("role"),
        account_status=raw.get("account_status"),
    )


class DetectionDetailsResponse(DetectionResultResponse):
    """A detection result with its video and uploader (admin views and ongoing lists)."""

    model_source: str | None
    video: VideoSummary | None
    user: UserSummary | None
    # Derived for list screens, so the client does not have to compute them.
    accident_count: int = 0
    first_accident_seconds: float | None = None
    processing_seconds: float | None = None  # started -> completed
    # Admin views only (None elsewhere, or when no alert was ever sent).
    alerts: AlertSummary | None = None

    @classmethod
    def from_joined(cls, raw: dict[str, Any]) -> "DetectionDetailsResponse":
        doc = DetectionDocument.model_validate(raw)
        base = DetectionResultResponse.from_document(doc)
        processing = (
            round((doc.completed_at - doc.started_at).total_seconds(), 2)
            if doc.started_at and doc.completed_at
            else None
        )
        alerts = raw.get("alerts")
        return cls(
            **base.model_dump(),
            model_source=doc.model_source,
            video=_video_summary(raw.get("video")),
            user=_user_summary(raw.get("user")),
            accident_count=len(doc.accident_timestamps),
            first_accident_seconds=(
                doc.accident_timestamps[0].start_seconds if doc.accident_timestamps else None
            ),
            processing_seconds=processing,
            alerts=AlertSummary.model_validate(alerts) if alerts else None,
        )


class AccidentMapPoint(_CamelModel):
    detection_id: str
    video_id: str
    latitude: float
    longitude: float
    location_name: str | None
    location_source: LocationSource | None
    confidence_score: float | None
    accident_count: int
    first_accident_seconds: float | None
    detected_at: datetime
    video_filename: str | None
    reported_by: str | None

    @classmethod
    def from_joined(cls, raw: dict[str, Any]) -> "AccidentMapPoint":
        doc = DetectionDocument.model_validate(raw)
        assert doc.location is not None
        video, user = raw.get("video") or {}, raw.get("user") or {}
        return cls(
            detection_id=doc.id_str,
            video_id=str(doc.video_id),
            latitude=doc.location.latitude,
            longitude=doc.location.longitude,
            location_name=doc.location_name,
            location_source=doc.location_source,
            confidence_score=doc.confidence_score,
            accident_count=len(doc.accident_timestamps),
            first_accident_seconds=(
                doc.accident_timestamps[0].start_seconds if doc.accident_timestamps else None
            ),
            detected_at=doc.completed_at or doc.created_at,
            video_filename=video.get("filename"),
            reported_by=user.get("full_name"),
        )


class DetectionStatsResponse(_CamelModel):
    total: int = 0
    pending: int = 0
    processing: int = 0
    completed: int = 0
    failed: int = 0
    accidents: int = 0
    no_accidents: int = 0
    users: int = 0


# ---------------------------------------------------------------------- user dashboard


class DashboardSummary(_CamelModel):
    total_videos: int = 0
    unchecked_videos: int = 0
    total_checks: int = 0
    completed: int = 0
    failed: int = 0
    ongoing: int = 0
    accidents_detected: int = 0
    no_accidents: int = 0
    accident_events: int = 0
    highest_confidence: float | None = None
    last_completed_at: datetime | None = None


class DailyActivity(_CamelModel):
    date: str  # YYYY-MM-DD in the requested time zone
    checks: int
    accidents: int
    failed: int = 0


class UserDashboardResponse(_CamelModel):
    summary: DashboardSummary
    recent_completed: list[DetectionDetailsResponse]
    recent_accidents: list[DetectionDetailsResponse]
    ongoing: list[DetectionDetailsResponse]
    accident_locations: list[AccidentMapPoint]
    activity: list[DailyActivity]
    timezone: str


# ---------------------------------------------------------------------- accident map (all users)


class AccidentLocation(_CamelModel):
    """One accident marker. Other users' markers carry no video or uploader details."""

    id: str
    latitude: float
    longitude: float
    location_name: str | None
    location_source: LocationSource | None
    confidence_score: float | None
    accident_count: int
    detected_at: datetime
    is_mine: bool
    video_id: str | None  # only for the caller's own accidents

    @classmethod
    def from_raw(cls, raw: dict[str, Any], viewer_id: Any) -> "AccidentLocation":
        point = raw["location"]["coordinates"]  # GeoJSON: [lng, lat]
        mine = raw.get("user_id") == viewer_id
        confidence = raw.get("confidence_score")
        return cls(
            id=str(raw["_id"]),
            latitude=float(point[1]),
            longitude=float(point[0]),
            location_name=raw.get("location_name"),
            location_source=raw.get("location_source"),
            confidence_score=round(confidence, 4) if confidence is not None else None,
            accident_count=len(raw.get("accident_timestamps") or []),
            detected_at=raw.get("completed_at") or raw["created_at"],
            is_mine=mine,
            video_id=str(raw["video_id"]) if mine else None,
        )


class AccidentLocationsResponse(_CamelModel):
    total: int  # all matching accidents (may exceed len(locations) when limited)
    locations: list[AccidentLocation]


# ---------------------------------------------------------------------- admin dashboard


class AdminDashboardSummary(DashboardSummary):
    total_users: int = 0  # registered non-admin accounts
    active_users: int = 0  # users who have run at least one check
    users_with_accidents: int = 0
    pending: int = 0
    processing: int = 0
    accident_rate: float | None = None  # accidents / completed checks


class TopReporter(_CamelModel):
    user_id: str
    full_name: str | None
    email: str | None
    checks: int
    accidents: int
    last_check_at: datetime | None

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "TopReporter":
        user = raw.get("user") or {}
        return cls(
            user_id=str(raw["_id"]),
            full_name=user.get("full_name"),
            email=user.get("email"),
            checks=raw["checks"],
            accidents=raw["accidents"],
            last_check_at=raw.get("last_check_at"),
        )


class ModelStatusResponse(_CamelModel):
    available: bool
    reason: str | None = None
    name: str | None = None
    classes: list[str] = []
    accident_classes: list[str] = []
    dataset: str | None = None
    base_model: str | None = None
    trained_at: str | None = None
    validation_metrics: dict[str, float] | None = None
    device: str | None = None
    confidence_threshold: float
    sample_fps: float


class AdminDashboardResponse(_CamelModel):
    summary: AdminDashboardSummary
    model: ModelStatusResponse
    recent_accidents: list[DetectionDetailsResponse]
    recent_completed: list[DetectionDetailsResponse]
    recent_failed: list[DetectionDetailsResponse]
    ongoing: list[DetectionDetailsResponse]
    top_reporters: list[TopReporter]
    accident_locations: list[AccidentMapPoint]
    activity: list[DailyActivity]
    timezone: str
    # Full detection list (same items, filters, search and sort as GET /admin/detections).
    detections: PaginatedResponse[DetectionDetailsResponse]
