"""Video metadata stored in MongoDB."""

from datetime import datetime

from bson import ObjectId

from app.repositories.base import TimestampedDocumentModel


class VideoDocument(TimestampedDocumentModel):
    owner_id: ObjectId
    filename: str
    content_type: str
    size_bytes: int
    storage_key: str
    url: str
    description: str | None = None
    uploaded_at: datetime
