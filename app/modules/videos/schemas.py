"""Video response schemas."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.common.types import MongoDocument
from app.modules.detection.models import DetectionStatus
from app.modules.videos.models import VideoDocument


class VideoResponse(BaseModel):
    model_config = ConfigDict(
        arbitrary_types_allowed=True, alias_generator=to_camel, populate_by_name=True
    )

    id: str
    owner_id: str
    filename: str
    content_type: str
    size_bytes: int
    url: str
    description: str | None
    uploaded_at: datetime
    created_at: datetime
    # Latest accident detection run for this video; null when detection was never started.
    detection_status: DetectionStatus | None = None
    # True once detection finished successfully: show "View details" instead of "Detect".
    is_detection_completed: bool = False
    accident_detected: bool | None = None

    @classmethod
    def from_document(
        cls, video: VideoDocument, detection: MongoDocument | None = None
    ) -> "VideoResponse":
        status = DetectionStatus(detection["detection_status"]) if detection else None
        accident_detected = detection.get("accident_detected") if detection else None
        return cls(
            id=video.id_str,
            owner_id=str(video.owner_id),
            filename=video.filename,
            content_type=video.content_type,
            size_bytes=video.size_bytes,
            url=video.url,
            description=video.description,
            uploaded_at=video.uploaded_at,
            created_at=video.created_at,
            detection_status=status,
            is_detection_completed=status == DetectionStatus.COMPLETED,
            accident_detected=accident_detected,
        )


class VideoOwnerOption(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    user_id: str
    full_name: str
    email: str
    video_count: int
