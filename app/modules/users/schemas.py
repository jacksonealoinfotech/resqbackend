"""Pydantic API schemas for the user domain. Password hashes are never part of any response."""

from datetime import datetime

from pydantic import EmailStr, Field, field_validator

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.schemas import BaseSchema, IDSchema, RequestSchema, TimestampSchema
from app.common.validators import normalize_email, normalize_phone, validate_password_strength
from app.modules.auth.policies import evaluate_access, permissions_for
from app.modules.users.models import UserDocument


class UserProfileResponse(IDSchema, TimestampSchema):
    """Safe public view of an account."""

    full_name: str
    email: str
    phone: str
    role: UserRole
    account_status: AccountStatus
    approval_status: ApprovalStatus
    organization_name: str | None = None
    designation: str | None = None
    address: str | None = None
    is_email_verified: bool
    last_login_at: datetime | None = None

    @classmethod
    def from_document(cls, user: UserDocument) -> "UserProfileResponse":
        return cls.model_validate(_safe_fields(user))


class AuthUserResponse(UserProfileResponse):
    """Profile plus the server-computed authorization state used by the frontend for routing."""

    access_granted: bool = Field(
        description="True when the account may use its role's protected features."
    )
    permissions: list[str] = Field(description="UI permission hints (never trusted server-side).")

    @classmethod
    def from_document(cls, user: UserDocument) -> "AuthUserResponse":
        return cls.model_validate(
            {
                **_safe_fields(user),
                "access_granted": evaluate_access(user).granted,
                "permissions": permissions_for(user),
            }
        )


def _safe_fields(user: UserDocument) -> dict[str, object]:
    """Explicit allow-list of exposed fields (no password hash, no internal review metadata)."""
    return {
        "id": user.id_str,
        "full_name": user.full_name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role,
        "account_status": user.account_status,
        "approval_status": user.approval_status,
        "organization_name": user.organization_name,
        "designation": user.designation,
        "address": user.address,
        "is_email_verified": user.is_email_verified,
        "last_login_at": user.last_login_at,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
    }


class UserProfileUpdateRequest(RequestSchema):
    """Self-service profile update. Role, status and email cannot be changed here."""

    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, max_length=32)

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value is not None else None


# ---------------------------------------------------------------------- admin user management


class AdminUserResponse(UserProfileResponse):
    """Account as seen by administrators: profile plus block history."""

    blocked_at: datetime | None = None
    blocked_by: str | None = None
    block_reason: str | None = None
    unblocked_at: datetime | None = None
    unblocked_by: str | None = None

    @classmethod
    def from_document(cls, user: UserDocument) -> "AdminUserResponse":
        return cls.model_validate(
            {
                **_safe_fields(user),
                "blocked_at": user.blocked_at,
                "blocked_by": str(user.blocked_by) if user.blocked_by else None,
                "block_reason": user.block_reason,
                "unblocked_at": user.unblocked_at,
                "unblocked_by": str(user.unblocked_by) if user.unblocked_by else None,
            }
        )


class UserActivity(BaseSchema):
    videos_uploaded: int = 0
    detection_checks: int = 0
    completed_checks: int = 0
    failed_checks: int = 0
    accidents_detected: int = 0
    last_check_at: datetime | None = None


class AdminUserDetailResponse(AdminUserResponse):
    activity: UserActivity


class UserStatsResponse(BaseSchema):
    total: int = 0
    admins: int = 0
    users: int = 0
    responders: int = 0
    active: int = 0
    inactive: int = 0
    blocked: int = 0
    pending_responders: int = 0
    new_last_7_days: int = 0


class AdminUserUpdateRequest(RequestSchema):
    """Fields an administrator may edit. Role and status have dedicated, audited operations."""

    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    email: EmailStr | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    is_email_verified: bool | None = None
    # Responder accounts only
    organization_name: str | None = Field(default=None, min_length=2, max_length=200)
    designation: str | None = Field(default=None, min_length=2, max_length=120)
    address: str | None = Field(default=None, min_length=3, max_length=500)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str | None) -> str | None:
        return normalize_email(value) if value is not None else None

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str | None) -> str | None:
        return normalize_phone(value) if value is not None else None


class BlockUserRequest(RequestSchema):
    reason: str = Field(min_length=3, max_length=500, description="Shown in the admin console")


class AdminPasswordResetRequest(RequestSchema):
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password_strength(value)
