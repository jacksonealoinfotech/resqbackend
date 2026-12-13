"""Persistence for accident detection results."""

from datetime import datetime

from bson import ObjectId
from pymongo import DESCENDING, IndexModel, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.common.types import MongoDocument
from app.modules.detection.models import ACTIVE_STATUSES, DetectionDocument
from app.repositories.base import BaseRepository

DETECTIONS_COLLECTION = "accident_detections"
DETECTION_INDEXES = [
    IndexModel([("video_id", 1)], name="ux_detections_video", unique=True),
    IndexModel([("user_id", 1), ("created_at", DESCENDING)], name="ix_detections_user_created"),
]


class DetectionRepository(BaseRepository[DetectionDocument]):
    collection_name = DETECTIONS_COLLECTION
    model = DetectionDocument

    async def get_for_video(self, video_id: ObjectId) -> DetectionDocument | None:
        return await self.find_one({"video_id": video_id})

    async def start_run(
        self, fresh: DetectionDocument, *, stale_before: datetime
    ) -> tuple[DetectionDocument, DetectionDocument | None, bool]:
        """Atomically replace the video's result with a new pending run.

        Returns (current, previous, started). When a run is already active and not stale, nothing
        changes and `started` is False. The unique index on video_id makes concurrent requests
        safe: only one of them can create or reset the document.
        """
        fields = fresh.to_document()
        fields.pop("_id")
        query: MongoDocument = {
            "video_id": fresh.video_id,
            "$or": [
                {"detection_status": {"$nin": [s.value for s in ACTIVE_STATUSES]}},
                {"updated_at": {"$lt": stale_before}},
            ],
        }
        try:
            previous_raw = await self.collection.find_one_and_update(
                query,
                {"$set": fields, "$setOnInsert": {"_id": fresh.id}},
                upsert=True,
                return_document=ReturnDocument.BEFORE,
            )
        except DuplicateKeyError:
            existing = await self.get_for_video(fresh.video_id)
            if existing is None:  # deleted in between; extremely unlikely
                raise
            return existing, None, False
        current = await self.get_for_video(fresh.video_id)
        assert current is not None
        return current, self._to_model(previous_raw), True

    async def update_run(
        self, detection_id: ObjectId, run_id: str, fields: MongoDocument
    ) -> DetectionDocument | None:
        """Update the document only while `run_id` still owns it (None if superseded)."""
        return await self.update_fields(detection_id, fields, extra_filter={"run_id": run_id})
