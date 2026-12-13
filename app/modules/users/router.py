"""Self-service user profile endpoints (`/api/v1/users`)."""

from fastapi import APIRouter, Depends

from app.core.responses import SuccessResponse
from app.modules.audit.dependencies import get_request_context
from app.modules.audit.service import RequestContext
from app.modules.auth.dependencies import require_active_user
from app.modules.users.dependencies import get_user_service
from app.modules.users.models import UserDocument
from app.modules.users.schemas import UserProfileResponse, UserProfileUpdateRequest
from app.modules.users.service import UserService

router = APIRouter(prefix="/users", tags=["Users"])


@router.get("/me", response_model=SuccessResponse[UserProfileResponse], summary="My profile")
async def get_my_profile(
    user: UserDocument = Depends(require_active_user),
) -> SuccessResponse[UserProfileResponse]:
    return SuccessResponse(data=UserProfileResponse.from_document(user))


@router.patch(
    "/me", response_model=SuccessResponse[UserProfileResponse], summary="Update my profile"
)
async def update_my_profile(
    data: UserProfileUpdateRequest,
    user: UserDocument = Depends(require_active_user),
    context: RequestContext = Depends(get_request_context),
    service: UserService = Depends(get_user_service),
) -> SuccessResponse[UserProfileResponse]:
    updated = await service.update_profile(user, data, context)
    return SuccessResponse(data=UserProfileResponse.from_document(updated))
