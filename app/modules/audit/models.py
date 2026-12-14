"""Audit log document and action catalogue (`audit_logs` collection)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.common.utils import utc_now
from app.repositories.base import MongoDocumentModel


class AuditAction(StrEnum):
    """Catalogue of audited actions. Add new actions here as later modules need them."""

    ADMIN_PROVISIONED = "ADMIN_PROVISIONED"
    USER_REGISTERED = "USER_REGISTERED"
    RESPONDER_REGISTRATION_SUBMITTED = "RESPONDER_REGISTRATION_SUBMITTED"
    LOGIN_SUCCEEDED = "LOGIN_SUCCEEDED"
    LOGIN_FAILED = "LOGIN_FAILED"
    LOGIN_BLOCKED = "LOGIN_BLOCKED"
    LOGOUT = "LOGOUT"
    REFRESH_TOKEN_REUSE_DETECTED = "REFRESH_TOKEN_REUSE_DETECTED"  # noqa: S105 (action name)
    PASSWORD_CHANGED = "PASSWORD_CHANGED"  # noqa: S105 (action name)
    PROFILE_UPDATED = "PROFILE_UPDATED"
    RESPONDER_APPROVED = "RESPONDER_APPROVED"
    RESPONDER_REJECTED = "RESPONDER_REJECTED"
    ACCOUNT_STATUS_CHANGED = "ACCOUNT_STATUS_CHANGED"
    USER_UPDATED_BY_ADMIN = "USER_UPDATED_BY_ADMIN"
    PASSWORD_RESET_BY_ADMIN = "PASSWORD_RESET_BY_ADMIN"  # noqa: S105 (action name)


class AuditTargetType(StrEnum):
    USER = "USER"


class AuditLogDocument(MongoDocumentModel):
    """Immutable record of a security-relevant action. Never contains secrets."""

    actor_user_id: ObjectId | None = None  # None = system / anonymous actor
    actor_role: str | None = None
    action: AuditAction
    target_type: AuditTargetType | None = None
    target_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    ip_address: str | None = None
    user_agent: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
