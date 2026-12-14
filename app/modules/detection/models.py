"""Accident detection results stored in MongoDB (one document per video: the latest run)."""

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from bson import ObjectId
from pydantic import BaseModel, Field

from app.repositories.base import TimestampedDocumentModel


class DetectionStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


ACTIVE_STATUSES = (DetectionStatus.PENDING, DetectionStatus.PROCESSING)


class AccidentTimestamp(BaseModel):
    """One accident event: a run of positive frames merged in time."""

    start_seconds: float
    end_seconds: float
    peak_seconds: float
    confidence: float
    frame_hits: int


class LocationSource(StrEnum):
    DEFAULT = "default"  # configured fallback (DEFAULT_ACCIDENT_*), not measured
    GPS = "gps"  # reserved for footage that carries real coordinates


class GeoPoint(BaseModel):
    """GeoJSON point (MongoDB 2dsphere format): coordinates are [longitude, latitude]."""

    type: Literal["Point"] = "Point"
    coordinates: list[float]

    @classmethod
    def from_lat_lng(cls, latitude: float, longitude: float) -> "GeoPoint":
        return cls(coordinates=[longitude, latitude])

    @property
    def latitude(self) -> float:
        return self.coordinates[1]

    @property
    def longitude(self) -> float:
        return self.coordinates[0]


class DetectionDocument(TimestampedDocumentModel):
    video_id: ObjectId
    user_id: ObjectId
    # Identifies one processing run; a restarted (stale) job can no longer write its results.
    run_id: str = Field(default_factory=lambda: uuid4().hex)
    detection_status: DetectionStatus = DetectionStatus.PENDING
    accident_detected: bool | None = None
    confidence_score: float | None = None
    accident_timestamps: list[AccidentTimestamp] = Field(default_factory=list)
    processed_video_path: str | None = None
    processed_video_key: str | None = None
    progress: float = 0.0
    error_message: str | None = None
    warnings: list[str] = Field(default_factory=list)

    # Set only when an accident is detected; indexed (2dsphere) for map queries.
    location: GeoPoint | None = None
    location_name: str | None = None
    location_source: LocationSource | None = None

    # Reproducibility: which model and parameters produced this result.
    model_name: str | None = None
    model_source: str | None = None
    confidence_threshold: float | None = None
    sample_fps: float | None = None
    video_duration_seconds: float | None = None
    frames_analyzed: int | None = None

    started_at: datetime | None = None
    completed_at: datetime | None = None
