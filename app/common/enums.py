"""Domain-wide enumerations.

Values are stored verbatim in MongoDB and returned by the API, so they must never be renamed
without a data migration.
"""

from enum import StrEnum


class UserRole(StrEnum):
    """Application roles. Roles are assigned by the backend only, never by client input."""

    ADMIN = "ADMIN"
    USER = "USER"
    EMERGENCY_RESPONDER = "EMERGENCY_RESPONDER"


class AccountStatus(StrEnum):
    """Lifecycle of the account itself, independent of responder approval."""

    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    SUSPENDED = "SUSPENDED"


class ApprovalStatus(StrEnum):
    """Administrator approval state. Only EMERGENCY_RESPONDER accounts require approval."""

    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ClientPortal(StrEnum):
    """Web application making the request (sent in the client header).

    Each portal only admits specific roles (see auth.policies.PORTAL_ROLES).
    """

    ADMIN = "admin"
    USER = "user"


class TokenType(StrEnum):
    """JWT and session token types."""

    ACCESS = "access"
    REFRESH = "refresh"
