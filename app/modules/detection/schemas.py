"""Accident detection API schemas (camelCase on the wire, like the videos module)."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.modules.detection.models import DetectionDocument, DetectionStatus


class _CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class AccidentTimestampResponse(_CamelModel):
    start_seconds: float
    end_seconds: float
    peak_seconds: float
    confidence: float
    frame_hits: int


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
