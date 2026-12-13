"""User domain specific exceptions."""

from app.core.constants import ErrorCode
from app.core.exceptions import ResourceConflictError, ResourceNotFoundError


class UserNotFoundError(ResourceNotFoundError):
    """Raised when requested user cannot be found."""

    def __init__(self, identifier: str | None = None) -> None:
        super().__init__(resource="User", identifier=identifier)


class EmailAlreadyRegisteredError(ResourceConflictError):
    """Raised when an email address is already registered (checked via the unique index)."""

    def __init__(self) -> None:
        super().__init__(
            message="An account with this email address already exists.",
            error_code=ErrorCode.EMAIL_ALREADY_REGISTERED,
        )
