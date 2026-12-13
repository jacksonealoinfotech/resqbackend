"""Single source of truth for account-level authorization decisions.

Every guard dependency, the `/auth/me` response and login all use `evaluate_access`, so the
rules for "may this account use protected features?" live in exactly one place.
The rules fail closed: any unexpected combination of role and approval status denies access.
"""

from dataclasses import dataclass

from app.common.enums import AccountStatus, ApprovalStatus, ClientPortal, UserRole
from app.core.constants import ErrorCode
from app.modules.users.models import UserDocument


@dataclass(frozen=True, slots=True)
class AccessDecision:
    granted: bool
    error_code: ErrorCode | None = None
    message: str | None = None


_GRANTED = AccessDecision(granted=True)

# Approval states under which each role may use protected features.
_ALLOWED_APPROVAL: dict[UserRole, frozenset[ApprovalStatus]] = {
    UserRole.ADMIN: frozenset({ApprovalStatus.NOT_REQUIRED}),
    UserRole.USER: frozenset({ApprovalStatus.NOT_REQUIRED}),
    UserRole.EMERGENCY_RESPONDER: frozenset({ApprovalStatus.APPROVED}),
}


def evaluate_account_status(user: UserDocument) -> AccessDecision:
    """Only ACTIVE accounts may authenticate or call any protected endpoint."""
    if user.account_status != AccountStatus.ACTIVE:
        return AccessDecision(
            granted=False,
            error_code=ErrorCode.ACCOUNT_NOT_ACTIVE,
            message="This account is not active. Please contact the SafeRoad administrator.",
        )
    return _GRANTED


def evaluate_access(user: UserDocument) -> AccessDecision:
    """Decide whether the account may use protected (role) features."""
    status_decision = evaluate_account_status(user)
    if not status_decision.granted:
        return status_decision

    if user.approval_status in _ALLOWED_APPROVAL.get(user.role, frozenset()):
        return _GRANTED

    if user.approval_status == ApprovalStatus.REJECTED:
        return AccessDecision(
            granted=False,
            error_code=ErrorCode.APPROVAL_REJECTED,
            message="Your responder application was not approved.",
        )
    return AccessDecision(
        granted=False,
        error_code=ErrorCode.APPROVAL_PENDING,
        message="Your responder application is awaiting administrator approval.",
    )


# Which roles may open a session in which web application.
PORTAL_ROLES: dict[ClientPortal, frozenset[UserRole]] = {
    ClientPortal.ADMIN: frozenset({UserRole.ADMIN}),
    ClientPortal.USER: frozenset({UserRole.USER, UserRole.EMERGENCY_RESPONDER}),
}


def portal_allows(portal: ClientPortal, user: UserDocument) -> bool:
    return user.role in PORTAL_ROLES[portal]


class Permission:
    """Permission strings sent to the frontend for UI gating only.

    They never grant anything on their own: the backend enforces access with role guards.
    """

    DASHBOARD_VIEW = "dashboard:view"
    PROFILE_MANAGE = "profile:manage"
    APPLICATION_VIEW = "application:view"
    RESPONDERS_REVIEW = "responders:review"


_ROLE_PERMISSIONS: dict[UserRole, tuple[str, ...]] = {
    UserRole.ADMIN: (
        Permission.DASHBOARD_VIEW,
        Permission.PROFILE_MANAGE,
        Permission.RESPONDERS_REVIEW,
    ),
    UserRole.USER: (Permission.DASHBOARD_VIEW, Permission.PROFILE_MANAGE),
    UserRole.EMERGENCY_RESPONDER: (Permission.DASHBOARD_VIEW, Permission.PROFILE_MANAGE),
}


def permissions_for(user: UserDocument) -> list[str]:
    """Permissions for UI gating, derived from role and current access decision."""
    if not evaluate_access(user).granted:
        # Unapproved responders may only view their own application status.
        if user.role == UserRole.EMERGENCY_RESPONDER and evaluate_account_status(user).granted:
            return [Permission.APPLICATION_VIEW]
        return []
    return list(_ROLE_PERMISSIONS.get(user.role, ()))
