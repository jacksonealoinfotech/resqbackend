"""Authentication and authorization dependencies.

Guard hierarchy (each builds on the previous one):

    get_current_user           valid access token for an existing account        else 401
    require_active_user        ... whose account_status is ACTIVE                 else 403
    require_authorized_user    ... allowed to use protected features (responders
                               must be APPROVED; see auth.policies)               else 403
    require_roles(*roles)      ... and holds one of the given roles               else 403

Role and approval state always come from the database, never from token claims or request data.
"""

from collections.abc import Awaitable, Callable

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.common.validators import parse_object_id
from app.core.constants import ErrorCode
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.security import decode_access_token
from app.db.mongo import get_db
from app.modules.audit.dependencies import get_audit_service
from app.modules.audit.service import AuditService
from app.modules.auth.policies import AccessDecision, evaluate_access, evaluate_account_status
from app.modules.auth.repository import AuthRepository
from app.modules.auth.service import AuthService
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository

http_bearer = HTTPBearer(auto_error=False)


def get_auth_service(
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
    audit: AuditService = Depends(get_audit_service),
) -> AuthService:
    return AuthService(auth_repo=AuthRepository(db), user_repo=UserRepository(db), audit=audit)


def _deny(decision: AccessDecision) -> PermissionDeniedError:
    return PermissionDeniedError(
        message=decision.message or "Access denied.",
        error_code=decision.error_code or ErrorCode.PERMISSION_DENIED,
    )


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(http_bearer),
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
) -> UserDocument:
    """Validate the Bearer access token and load the account it identifies."""
    if credentials is None or not credentials.credentials:
        raise AuthenticationError("Authentication is required.")

    payload = decode_access_token(credentials.credentials)
    user_id = parse_object_id(str(payload.get("sub", "")))
    if user_id is None:
        raise AuthenticationError("Invalid authentication token.")

    user = await UserRepository(db).get_by_id(user_id)
    if user is None:
        raise AuthenticationError("Invalid authentication token.")

    request.state.user_id = user.id_str  # rate limiting and log correlation
    return user


async def require_active_user(user: UserDocument = Depends(get_current_user)) -> UserDocument:
    """Authenticated and ACTIVE. Pending/rejected responders pass (they may view their status)."""
    decision = evaluate_account_status(user)
    if not decision.granted:
        raise _deny(decision)
    return user


async def require_authorized_user(
    user: UserDocument = Depends(require_active_user),
) -> UserDocument:
    """ACTIVE and allowed to use protected features (approved, if a responder)."""
    decision = evaluate_access(user)
    if not decision.granted:
        raise _deny(decision)
    return user


def require_roles(*allowed_roles: UserRole) -> Callable[..., Awaitable[UserDocument]]:
    """Dependency factory: authorized user holding one of `allowed_roles` (no implicit bypass)."""
    allowed = frozenset(allowed_roles)

    async def _role_guard(user: UserDocument = Depends(require_authorized_user)) -> UserDocument:
        if user.role not in allowed:
            raise PermissionDeniedError("You do not have permission to access this resource.")
        return user

    return _role_guard


require_admin = require_roles(UserRole.ADMIN)
require_user = require_roles(UserRole.USER)
require_approved_responder = require_roles(UserRole.EMERGENCY_RESPONDER)
