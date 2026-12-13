"""Pydantic API schemas for the user domain. Password hashes are never part of any response."""

from datetime import datetime

from pydantic import Field, field_validator

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.schemas import IDSchema, RequestSchema, TimestampSchema
from app.common.validators import normalize_phone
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
