"""Administrator endpoints for reviewing responder applications (`/api/v1/admin/responders`).

Every route requires an ACTIVE ADMIN (enforced per route through `require_admin`).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import ApprovalStatus
from app.common.types import MongoDocument
from app.core.constants import DEFAULT_PAGE, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.responses import SuccessResponse
from app.db.mongo import get_db
from app.modules.audit.dependencies import get_audit_service, get_request_context
from app.modules.audit.service import AuditService, RequestContext
from app.modules.auth.dependencies import require_admin
from app.modules.responders.schemas import (
    ApproveResponderRequest,
    RejectResponderRequest,
    ResponderApplicationResponse,
)
from app.modules.responders.service import ResponderReviewService
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository

router = APIRouter(prefix="/admin/responders", tags=["Admin · Responder Approval"])


def get_review_service(
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
    audit: AuditService = Depends(get_audit_service),
) -> ResponderReviewService:
    return ResponderReviewService(UserRepository(db), audit)


def get_pagination(
    page: Annotated[int, Query(ge=1)] = DEFAULT_PAGE,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> PaginationParams:
    return PaginationParams(page=page, page_size=page_size)


AdminUser = Annotated[UserDocument, Depends(require_admin)]
ReviewService = Annotated[ResponderReviewService, Depends(get_review_service)]
SearchQuery = Annotated[
    str | None, Query(max_length=100, description="Name, email or organization")
]


@router.get(
    "/pending",
    response_model=SuccessResponse[PaginatedResponse[ResponderApplicationResponse]],
    summary="List pending responder applications (newest first)",
)
async def list_pending(
    _: AdminUser,
    service: ReviewService,
    pagination: PaginationParams = Depends(get_pagination),
    search: SearchQuery = None,
) -> SuccessResponse[PaginatedResponse[ResponderApplicationResponse]]:
    page = await service.list_applications(pagination, ApprovalStatus.PENDING, search)
    return SuccessResponse(data=page)


@router.get(
    "",
    response_model=SuccessResponse[PaginatedResponse[ResponderApplicationResponse]],
    summary="List responders, optionally filtered by approval status",
)
async def list_responders(
    _: AdminUser,
    service: ReviewService,
    pagination: PaginationParams = Depends(get_pagination),
    approval_status: Annotated[ApprovalStatus | None, Query(alias="status")] = None,
    search: SearchQuery = None,
) -> SuccessResponse[PaginatedResponse[ResponderApplicationResponse]]:
    page = await service.list_applications(pagination, approval_status, search)
    return SuccessResponse(data=page)


@router.get(
    "/{responder_id}",
    response_model=SuccessResponse[ResponderApplicationResponse],
    summary="View a responder application",
)
async def get_responder(
    responder_id: str, _: AdminUser, service: ReviewService
) -> SuccessResponse[ResponderApplicationResponse]:
    user = await service.get_application(responder_id)
    return SuccessResponse(data=ResponderApplicationResponse.from_document(user))


@router.patch(
    "/{responder_id}/approve",
    response_model=SuccessResponse[ResponderApplicationResponse],
    summary="Approve a PENDING responder application (409 if already decided)",
)
async def approve_responder(
    responder_id: str,
    admin: AdminUser,
    service: ReviewService,
    data: ApproveResponderRequest | None = None,
    context: RequestContext = Depends(get_request_context),
) -> SuccessResponse[ResponderApplicationResponse]:
    user = await service.approve(responder_id, admin, data.note if data else None, context)
    return SuccessResponse(
        data=ResponderApplicationResponse.from_document(user), message="Responder approved."
    )


@router.patch(
    "/{responder_id}/reject",
    response_model=SuccessResponse[ResponderApplicationResponse],
    summary="Reject a PENDING responder application (409 if already decided)",
)
async def reject_responder(
    responder_id: str,
    data: RejectResponderRequest,
    admin: AdminUser,
    service: ReviewService,
    context: RequestContext = Depends(get_request_context),
) -> SuccessResponse[ResponderApplicationResponse]:
    user = await service.reject(responder_id, admin, data.reason, context)
    return SuccessResponse(
        data=ResponderApplicationResponse.from_document(user), message="Responder rejected."
    )
