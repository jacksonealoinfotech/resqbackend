"""Index bootstrap. Each module declares its own indexes; they are created idempotently at startup.

`create_indexes` is a no-op for indexes that already exist with the same specification, so this
replaces schema migrations for index management. Changing an existing index's options requires
dropping it first (do that deliberately, never automatically).
"""

from collections.abc import Sequence

from pymongo import IndexModel
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.core.logging import get_logger

logger = get_logger("mongodb_indexes")


def _collection_index_specs() -> dict[str, Sequence[IndexModel]]:
    # Imported lazily to avoid import cycles between modules and the db package.
    from app.modules.audit.repository import AUDIT_LOG_INDEXES, AUDIT_LOGS_COLLECTION
    from app.modules.auth.repository import REFRESH_TOKEN_INDEXES, REFRESH_TOKENS_COLLECTION
    from app.modules.cameras.repository import (
        CAMERA_INDEXES,
        CAMERAS_COLLECTION,
        INCIDENT_INDEXES,
        INCIDENTS_COLLECTION,
    )
    from app.modules.detection.repository import DETECTION_INDEXES, DETECTIONS_COLLECTION
    from app.modules.notifications.repository import (
        NOTIFICATION_INDEXES,
        NOTIFICATIONS_COLLECTION,
    )
    from app.modules.users.repository import USER_INDEXES, USERS_COLLECTION
    from app.modules.videos.repository import VIDEO_INDEXES, VIDEOS_COLLECTION

    return {
        USERS_COLLECTION: USER_INDEXES,
        VIDEOS_COLLECTION: VIDEO_INDEXES,
        REFRESH_TOKENS_COLLECTION: REFRESH_TOKEN_INDEXES,
        AUDIT_LOGS_COLLECTION: AUDIT_LOG_INDEXES,
        DETECTIONS_COLLECTION: DETECTION_INDEXES,
        CAMERAS_COLLECTION: CAMERA_INDEXES,
        INCIDENTS_COLLECTION: INCIDENT_INDEXES,
        NOTIFICATIONS_COLLECTION: NOTIFICATION_INDEXES,
    }


async def ensure_indexes(db: AsyncDatabase[MongoDocument]) -> None:
    """Create all declared indexes (idempotent)."""
    for collection_name, indexes in _collection_index_specs().items():
        if indexes:
            await db[collection_name].create_indexes(list(indexes))
            logger.info("indexes_ensured", collection=collection_name, count=len(indexes))
