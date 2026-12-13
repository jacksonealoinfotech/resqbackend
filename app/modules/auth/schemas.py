"""Authentication request and response schemas.

Registration schemas inherit `RequestSchema` (extra fields forbidden): a request that includes
`role`, `approvalStatus`, `accountStatus` or any other unexpected field is rejected with 422.
"""

from typing import Self

from pydantic import EmailStr, Field, field_validator, model_validator

from app.common.schemas import BaseSchema, RequestSchema
from app.common.validators import normalize_email, normalize_phone, validate_password_strength
from app.modules.users.schemas import AuthUserResponse


class _RegistrationBase(RequestSchema):
    full_name: str = Field(min_length=2, max_length=120, description="Full name")
    email: EmailStr = Field(max_length=254, description="Email address")
    phone: str = Field(min_length=8, max_length=32, description="Phone number")
    password: str = Field(min_length=8, max_length=128, description="Account password")
    confirm_password: str = Field(min_length=1, max_length=128, description="Password again")

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return normalize_email(value)

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        return normalize_phone(value)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password_strength(value)

    @model_validator(mode="after")
    def _passwords_match(self) -> Self:
        if self.password != self.confirm_password:
            raise ValueError("Passwords do not match.")
        return self


class RegisterRequest(_RegistrationBase):
    """Public USER registration. The role is always assigned by the server."""


class ResponderRegisterRequest(_RegistrationBase):
    """Public emergency-responder application. Creates a PENDING account; never grants access."""

    organization_name: str = Field(
        min_length=2, max_length=160, description="Organization/hospital"
    )
    designation: str = Field(min_length=2, max_length=120, description="Job title or designation")
    address: str | None = Field(default=None, max_length=500, description="Optional address")

    @field_validator("address")
    @classmethod
    def _blank_address_to_none(cls, value: str | None) -> str | None:
        return value or None


class LoginRequest(RequestSchema):
    email: EmailStr = Field(max_length=254)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, value: str) -> str:
        return normalize_email(value)


class PasswordChangeRequest(RequestSchema):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password_strength(value)


class AccessTokenResponse(BaseSchema):
    """Access token returned in the body. The refresh token is only ever sent as a cookie."""

    access_token: str
    token_type: str = "bearer"  # noqa: S105 (OAuth token scheme, not a secret)
    expires_in: int = Field(description="Access-token lifetime in seconds")


class AuthSessionResponse(BaseSchema):
    user: AuthUserResponse
    tokens: AccessTokenResponse
