"""Refresh-token document (`refresh_tokens` collection) supporting rotation and family revocation."""

from datetime import datetime
from enum import StrEnum

from bson import ObjectId
from pydantic import Field

from app.common.utils import utc_now
from app.repositories.base import MongoDocumentModel


class RevocationReason(StrEnum):
    """Why a refresh token stopped being valid. Only replaying a ROTATED token signals theft."""

    ROTATED = "ROTATED"
    SESSION_REVOKED = "SESSION_REVOKED"  # family revoked: logout, reuse detection, access lost
    ALL_SESSIONS_REVOKED = "ALL_SESSIONS_REVOKED"  # e.g. password change


class RefreshTokenDocument(MongoDocumentModel):
    """Server-side record of an issued refresh token.

    Only the SHA-256 hash of the token is stored. All tokens descending from one login share a
    `family_id`; presenting an already-rotated token revokes the whole family (theft detection).
    """

    user_id: ObjectId
    token_hash: str
    family_id: str
    is_revoked: bool = False
    expires_at: datetime
    created_at: datetime = Field(default_factory=utc_now)
    revoked_at: datetime | None = None
    revocation_reason: RevocationReason | None = None
