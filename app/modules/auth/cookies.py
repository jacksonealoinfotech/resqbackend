"""Client-portal header, per-portal refresh-token cookies, and CSRF protection."""

from fastapi import Request, Response

from app.common.enums import ClientPortal
from app.core.config import get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import PermissionDeniedError

# The cookie is only sent to the auth routes (refresh/logout), never to other API calls.
REFRESH_COOKIE_PATH_SUFFIX = "/auth"


def _cookie_path() -> str:
    return f"{get_settings().API_V1_PREFIX}{REFRESH_COOKIE_PATH_SUFFIX}"


def refresh_cookie_name(portal: ClientPortal) -> str:
    return f"{get_settings().REFRESH_COOKIE_NAME}_{portal.value}"


def require_client_portal(request: Request) -> ClientPortal:
    """Dependency: the calling web app, taken from the client header.

    Required on login, refresh and logout. Because it is a custom header, a cross-site page cannot
    send it without a CORS preflight (which the origin allow-list rejects): this is the CSRF
    defence for the cookie-authenticated endpoints.
    """
    value = request.headers.get(get_settings().CLIENT_HEADER_NAME, "").strip().lower()
    try:
        return ClientPortal(value)
    except ValueError:
        raise PermissionDeniedError(
            message="Missing or invalid client application header.",
            error_code=ErrorCode.CSRF_VALIDATION_FAILED,
        ) from None


def set_refresh_cookie(response: Response, portal: ClientPortal, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=refresh_cookie_name(portal),
        value=raw_token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
        path=_cookie_path(),
        domain=settings.REFRESH_COOKIE_DOMAIN,
        secure=settings.REFRESH_COOKIE_SECURE,
        httponly=True,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
    )


def clear_refresh_cookie(response: Response, portal: ClientPortal) -> None:
    settings = get_settings()
    response.delete_cookie(
        key=refresh_cookie_name(portal),
        path=_cookie_path(),
        domain=settings.REFRESH_COOKIE_DOMAIN,
        secure=settings.REFRESH_COOKIE_SECURE,
        httponly=True,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
    )


def read_refresh_cookie(request: Request, portal: ClientPortal) -> str | None:
    return request.cookies.get(refresh_cookie_name(portal)) or None
