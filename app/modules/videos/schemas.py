"""Video response schemas."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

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

    @classmethod
    def from_document(cls, video: VideoDocument) -> "VideoResponse":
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
        )


class VideoOwnerOption(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    user_id: str
    full_name: str
    email: str
    video_count: int
