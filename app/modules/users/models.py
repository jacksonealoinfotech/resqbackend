"""User document stored in the `users` collection."""

from datetime import datetime

from bson import ObjectId

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.repositories.base import TimestampedDocumentModel


class UserDocument(TimestampedDocumentModel):
    """A registered principal (admin, user or emergency responder).

    `email` is always stored normalized (trimmed, lower-case) and is unique.
    `approval_status` is NOT_REQUIRED for ADMIN and USER and starts as PENDING for responders.
    """

    full_name: str
    email: str
    phone: str
    password_hash: str
    role: UserRole
    account_status: AccountStatus = AccountStatus.ACTIVE
    approval_status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED

    # Responder application details (None for other roles)
    organization_name: str | None = None
    designation: str | None = None
    address: str | None = None

    is_email_verified: bool = False

    approved_at: datetime | None = None
    approved_by: ObjectId | None = None
    rejected_at: datetime | None = None
    rejected_by: ObjectId | None = None
    rejection_reason: str | None = None
    review_note: str | None = None

    last_login_at: datetime | None = None

    # Administrative blocking (account_status SUSPENDED). Kept after unblocking for history.
    blocked_at: datetime | None = None
    blocked_by: ObjectId | None = None
    block_reason: str | None = None
    unblocked_at: datetime | None = None
    unblocked_by: ObjectId | None = None
    password_changed_at: datetime | None = None
