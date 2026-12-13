"""Data access for the append-only `audit_logs` collection."""

from pymongo import ASCENDING, DESCENDING, IndexModel

from app.modules.audit.models import AuditLogDocument
from app.repositories.base import BaseRepository

AUDIT_LOGS_COLLECTION = "audit_logs"

AUDIT_LOG_INDEXES = [
    IndexModel([("created_at", DESCENDING)], name="ix_audit_created"),
    IndexModel(
        [("actor_user_id", ASCENDING), ("created_at", DESCENDING)], name="ix_audit_actor_created"
    ),
    IndexModel(
        [("target_type", ASCENDING), ("target_id", ASCENDING), ("created_at", DESCENDING)],
        name="ix_audit_target_created",
    ),
    IndexModel([("action", ASCENDING), ("created_at", DESCENDING)], name="ix_audit_action_created"),
]


class AuditLogRepository(BaseRepository[AuditLogDocument]):
    """Append-only access: audit entries are inserted, never updated or deleted by the app."""

    collection_name = AUDIT_LOGS_COLLECTION
    model = AuditLogDocument
