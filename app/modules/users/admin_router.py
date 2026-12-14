"""Administrator user management endpoints (`/api/v1/admin/users`). ADMIN only."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.core.constants import DEFAULT_PAGE, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.responses import SuccessResponse
from app.db.mongo import get_db
from app.modules.audit.dependencies import get_audit_service, get_request_context
from app.modules.audit.service import AuditService, RequestContext
from app.modules.auth.dependencies import require_admin
from app.modules.auth.repository import AuthRepository
from app.modules.users.admin_service import AdminUserService
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import (
    AdminPasswordResetRequest,
    AdminUserDetailResponse,
    AdminUserResponse,
    AdminUserUpdateRequest,
    BlockUserRequest,
    UserStatsResponse,
)

router = APIRouter(prefix="/admin/users", tags=["Admin · User Management"])


def get_admin_user_service(
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
    audit: AuditService = Depends(get_audit_service),
) -> AdminUserService:
    return AdminUserService(UserRepository(db), AuthRepository(db), audit, db)


def get_pagination(
    page: Annotated[int, Query(ge=1)] = DEFAULT_PAGE,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> PaginationParams:
    return PaginationParams(page=page, page_size=page_size)


AdminUser = Annotated[UserDocument, Depends(require_admin)]
Service = Annotated[AdminUserService, Depends(get_admin_user_service)]
Context = Annotated[RequestContext, Depends(get_request_context)]


@router.get(
    "",
    response_model=SuccessResponse[PaginatedResponse[AdminUserResponse]],
    summary="List all accounts with filters and search",
)
async def list_users(
    _: AdminUser,
    service: Service,
    pagination: PaginationParams = Depends(get_pagination),
    role: Annotated[UserRole | None, Query()] = None,
    account_status: Annotated[AccountStatus | None, Query(alias="status")] = None,
    approval_status: Annotated[ApprovalStatus | None, Query(alias="approvalStatus")] = None,
    search: Annotated[str | None, Query(max_length=100, description="Name, email or phone")] = None,
    sort: Annotated[Literal["newest", "oldest", "name", "last_login"], Query()] = "newest",
) -> SuccessResponse[PaginatedResponse[AdminUserResponse]]:
    return SuccessResponse(
        data=await service.list_users(
            pagination,
            role=role,
            account_status=account_status,
            approval_status=approval_status,
            search=search,
            sort=sort,
        )
    )


@router.get(
    "/stats",
    response_model=SuccessResponse[UserStatsResponse],
    summary="Account counts by role and status",
)
async def user_stats(_: AdminUser, service: Service) -> SuccessResponse[UserStatsResponse]:
    return SuccessResponse(data=await service.stats())


@router.get(
    "/{user_id}",
    response_model=SuccessResponse[AdminUserDetailResponse],
    summary="Account details with upload and detection activity",
)
async def get_user(
    user_id: str, _: AdminUser, service: Service
) -> SuccessResponse[AdminUserDetailResponse]:
    return SuccessResponse(data=await service.get_detail(user_id))


@router.patch(
    "/{user_id}",
    response_model=SuccessResponse[AdminUserResponse],
    summary="Edit an account's profile (role and status are not editable here)",
)
async def update_user(
    user_id: str,
    data: AdminUserUpdateRequest,
    admin: AdminUser,
    service: Service,
    context: Context,
) -> SuccessResponse[AdminUserResponse]:
    user = await service.update_user(user_id, data, admin, context)
    return SuccessResponse(data=AdminUserResponse.from_document(user), message="User updated.")


@router.patch(
    "/{user_id}/block",
    response_model=SuccessResponse[AdminUserResponse],
    summary="Block an account: sign-in and API access stop immediately (409 if already blocked)",
)
async def block_user(
    user_id: str,
    data: BlockUserRequest,
    admin: AdminUser,
    service: Service,
    context: Context,
) -> SuccessResponse[AdminUserResponse]:
    user = await service.block_user(user_id, data.reason, admin, context)
    return SuccessResponse(data=AdminUserResponse.from_document(user), message="User blocked.")


@router.patch(
    "/{user_id}/unblock",
    response_model=SuccessResponse[AdminUserResponse],
    summary="Restore a blocked or inactive account (409 if already active)",
)
async def unblock_user(
    user_id: str, admin: AdminUser, service: Service, context: Context
) -> SuccessResponse[AdminUserResponse]:
    user = await service.unblock_user(user_id, admin, context)
    return SuccessResponse(data=AdminUserResponse.from_document(user), message="User unblocked.")


@router.patch(
    "/{user_id}/password",
    response_model=SuccessResponse[AdminUserResponse],
    summary="Set a new password for an account and sign it out everywhere",
)
async def reset_password(
    user_id: str,
    data: AdminPasswordResetRequest,
    admin: AdminUser,
    service: Service,
    context: Context,
) -> SuccessResponse[AdminUserResponse]:
    user = await service.reset_password(user_id, data.new_password, admin, context)
    return SuccessResponse(
        data=AdminUserResponse.from_document(user), message="Password reset. All sessions ended."
    )
