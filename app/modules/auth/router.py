"""Authentication API endpoints (`/api/v1/auth`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status

from app.common.enums import ClientPortal
from app.core.error_handlers import application_error_handler
from app.core.exceptions import ApplicationError
from app.core.rate_limit import rate_limit
from app.core.responses import MessageResponse, SuccessResponse
from app.modules.audit.dependencies import get_request_context
from app.modules.audit.service import RequestContext
from app.modules.auth.cookies import (
    clear_refresh_cookie,
    read_refresh_cookie,
    require_client_portal,
    set_refresh_cookie,
)
from app.modules.auth.dependencies import get_auth_service, require_active_user
from app.modules.auth.schemas import (
    AuthSessionResponse,
    LoginRequest,
    PasswordChangeRequest,
    RegisterRequest,
    ResponderRegisterRequest,
)
from app.modules.auth.service import AuthService
from app.modules.users.models import UserDocument
from app.modules.users.schemas import AuthUserResponse, UserProfileResponse

router = APIRouter(prefix="/auth", tags=["Authentication"])

# Registration and login are the brute-force / enumeration surface: keep them tightly limited.
_registration_limit = Depends(rate_limit(max_requests=5, window_seconds=60))
_login_limit = Depends(rate_limit(max_requests=10, window_seconds=60))


@router.post(
    "/register",
    response_model=SuccessResponse[UserProfileResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[_registration_limit],
    summary="Register a USER account (role is always USER)",
)
async def register(
    data: RegisterRequest,
    context: RequestContext = Depends(get_request_context),
    service: AuthService = Depends(get_auth_service),
) -> SuccessResponse[UserProfileResponse]:
    user = await service.register_user(data, context)
    return SuccessResponse(
        data=UserProfileResponse.from_document(user),
        message="Registration successful. You can now sign in.",
    )


@router.post(
    "/responder/register",
    response_model=SuccessResponse[UserProfileResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[_registration_limit],
    summary="Submit an emergency responder application (requires admin approval)",
)
async def register_responder(
    data: ResponderRegisterRequest,
    context: RequestContext = Depends(get_request_context),
    service: AuthService = Depends(get_auth_service),
) -> SuccessResponse[UserProfileResponse]:
    user = await service.register_responder(data, context)
    return SuccessResponse(
        data=UserProfileResponse.from_document(user),
        message=(
            "Application submitted. An administrator must approve it before responder "
            "features become available."
        ),
    )


# Portal = the calling web app from the X-SafeRoad-Client header ("admin" | "user"). It selects
# that app's refresh cookie, is checked against the account role, and acts as CSRF protection.
Portal = Annotated[ClientPortal, Depends(require_client_portal)]


@router.post(
    "/login",
    response_model=SuccessResponse[AuthSessionResponse],
    dependencies=[_login_limit],
    summary="Sign in (requires X-SafeRoad-Client: admin|user); sets the refresh cookie",
)
async def login(
    data: LoginRequest,
    response: Response,
    portal: Portal,
    context: RequestContext = Depends(get_request_context),
    service: AuthService = Depends(get_auth_service),
) -> SuccessResponse[AuthSessionResponse]:
    session = await service.login(data, portal, context)
    set_refresh_cookie(response, portal, session.raw_refresh_token)
    return SuccessResponse(data=session.body)


@router.post(
    "/refresh",
    response_model=SuccessResponse[AuthSessionResponse],
    summary="Rotate the portal's refresh cookie and obtain a new access token",
)
async def refresh(
    request: Request,
    response: Response,
    portal: Portal,
    context: RequestContext = Depends(get_request_context),
    service: AuthService = Depends(get_auth_service),
) -> SuccessResponse[AuthSessionResponse] | Response:
    try:
        session = await service.refresh(read_refresh_cookie(request, portal), portal, context)
    except ApplicationError as exc:
        # Build the error response here so the invalid cookie is also removed from the browser.
        error_response = await application_error_handler(request, exc)
        clear_refresh_cookie(error_response, portal)
        return error_response
    set_refresh_cookie(response, portal, session.raw_refresh_token)
    return SuccessResponse(data=session.body)


@router.post(
    "/logout",
    response_model=MessageResponse,
    summary="Revoke this session's refresh tokens and clear the portal's cookie",
)
async def logout(
    request: Request,
    response: Response,
    portal: Portal,
    context: RequestContext = Depends(get_request_context),
    service: AuthService = Depends(get_auth_service),
) -> MessageResponse:
    await service.logout(read_refresh_cookie(request, portal), context)
    clear_refresh_cookie(response, portal)
    return MessageResponse(message="Signed out successfully.")


@router.get(
    "/me",
    response_model=SuccessResponse[AuthUserResponse],
    summary="Current account profile and authorization state",
)
async def me(
    user: UserDocument = Depends(require_active_user),
) -> SuccessResponse[AuthUserResponse]:
    return SuccessResponse(data=AuthUserResponse.from_document(user))


@router.post(
    "/change-password",
    response_model=MessageResponse,
    summary="Change password and revoke all sessions (the client must sign in again)",
)
async def change_password(
    data: PasswordChangeRequest,
    user: UserDocument = Depends(require_active_user),
    context: RequestContext = Depends(get_request_context),
    service: AuthService = Depends(get_auth_service),
) -> MessageResponse:
    await service.change_password(user, data, context)
    return MessageResponse(message="Password updated. Please sign in again.")
