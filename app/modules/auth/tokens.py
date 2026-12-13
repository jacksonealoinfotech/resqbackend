"""Token factory: short-lived JWT access tokens and opaque rotatable refresh tokens."""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from app.common.utils import utc_now
from app.core.config import get_settings
from app.core.security import create_access_token, generate_secure_token, hash_token
from app.modules.auth.models import RefreshTokenDocument
from app.modules.auth.schemas import AccessTokenResponse
from app.modules.users.models import UserDocument


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access: AccessTokenResponse
    refresh_document: RefreshTokenDocument
    raw_refresh_token: str  # goes only into the HttpOnly cookie


def issue_tokens(user: UserDocument, family_id: str | None = None) -> IssuedTokens:
    """Create an access token and a new refresh token (optionally continuing a family).

    The JWT carries only the user id (`sub`) and role. The role claim is informational: every
    request reloads the user from MongoDB, so a stale or forged claim grants nothing.
    """
    settings = get_settings()
    access_token = create_access_token(subject=user.id_str, roles=[user.role.value])

    raw_refresh = generate_secure_token(32)
    refresh_document = RefreshTokenDocument(
        user_id=user.id,
        token_hash=hash_token(raw_refresh),
        family_id=family_id or uuid.uuid4().hex,
        expires_at=utc_now() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    return IssuedTokens(
        access=AccessTokenResponse(
            access_token=access_token, expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
        ),
        refresh_document=refresh_document,
        raw_refresh_token=raw_refresh,
    )
