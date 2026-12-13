"""Unit tests for input validators and the central access policy (no database needed)."""

import pytest

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.validators import (
    normalize_email,
    normalize_phone,
    parse_object_id,
    validate_password_strength,
)
from app.core.constants import ErrorCode
from app.modules.auth.policies import evaluate_access, permissions_for
from app.modules.users.models import UserDocument


def _user(role: UserRole, approval: ApprovalStatus, status: AccountStatus) -> UserDocument:
    return UserDocument(
        full_name="Policy Test",
        email="p@example.com",
        phone="+15551234567",
        password_hash="x",
        role=role,
        approval_status=approval,
        account_status=status,
    )


def test_normalize_email() -> None:
    assert normalize_email("  Mixed.Case@Example.COM ") == "mixed.case@example.com"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("+91 98765-43210", "+919876543210"), ("(555) 123 4567", "5551234567")],
)
def test_normalize_phone_valid(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", ["123", "+0123456789", "phone-number", "1" * 16])
def test_normalize_phone_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_phone(raw)


@pytest.mark.parametrize(
    "password", ["Short1!", "alllower1!", "ALLUPPER1!", "NoDigits!!", "NoSpecial12", " Padded1! "]
)
def test_weak_passwords_rejected(password: str) -> None:
    with pytest.raises(ValueError):
        validate_password_strength(password)


def test_strong_password_accepted() -> None:
    assert validate_password_strength("Str0ng!Pass") == "Str0ng!Pass"


def test_parse_object_id() -> None:
    assert parse_object_id("not-an-id") is None
    assert str(parse_object_id("65a1b2c3d4e5f60718293a4b")) == "65a1b2c3d4e5f60718293a4b"


@pytest.mark.parametrize(
    ("role", "approval", "status", "granted", "code"),
    [
        (UserRole.ADMIN, ApprovalStatus.NOT_REQUIRED, AccountStatus.ACTIVE, True, None),
        (UserRole.USER, ApprovalStatus.NOT_REQUIRED, AccountStatus.ACTIVE, True, None),
        (UserRole.EMERGENCY_RESPONDER, ApprovalStatus.APPROVED, AccountStatus.ACTIVE, True, None),
        (
            UserRole.EMERGENCY_RESPONDER,
            ApprovalStatus.PENDING,
            AccountStatus.ACTIVE,
            False,
            ErrorCode.APPROVAL_PENDING,
        ),
        (
            UserRole.EMERGENCY_RESPONDER,
            ApprovalStatus.REJECTED,
            AccountStatus.ACTIVE,
            False,
            ErrorCode.APPROVAL_REJECTED,
        ),
        # Fail closed on inconsistent data: a responder that somehow skipped review.
        (
            UserRole.EMERGENCY_RESPONDER,
            ApprovalStatus.NOT_REQUIRED,
            AccountStatus.ACTIVE,
            False,
            ErrorCode.APPROVAL_PENDING,
        ),
        (
            UserRole.EMERGENCY_RESPONDER,
            ApprovalStatus.APPROVED,
            AccountStatus.SUSPENDED,
            False,
            ErrorCode.ACCOUNT_NOT_ACTIVE,
        ),
        (
            UserRole.ADMIN,
            ApprovalStatus.NOT_REQUIRED,
            AccountStatus.INACTIVE,
            False,
            ErrorCode.ACCOUNT_NOT_ACTIVE,
        ),
    ],
)
def test_evaluate_access_matrix(
    role: UserRole,
    approval: ApprovalStatus,
    status: AccountStatus,
    granted: bool,
    code: ErrorCode | None,
) -> None:
    decision = evaluate_access(_user(role, approval, status))
    assert decision.granted is granted
    assert decision.error_code == code


def test_permissions_follow_access_decision() -> None:
    pending = _user(UserRole.EMERGENCY_RESPONDER, ApprovalStatus.PENDING, AccountStatus.ACTIVE)
    admin = _user(UserRole.ADMIN, ApprovalStatus.NOT_REQUIRED, AccountStatus.ACTIVE)
    suspended = _user(UserRole.USER, ApprovalStatus.NOT_REQUIRED, AccountStatus.SUSPENDED)
    assert permissions_for(pending) == ["application:view"]
    assert "responders:review" in permissions_for(admin)
    assert permissions_for(suspended) == []
