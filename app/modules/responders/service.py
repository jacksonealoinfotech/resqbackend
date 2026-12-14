"""Responder application review: list, inspect, approve, reject.

Approval is a one-way state machine: PENDING -> APPROVED or PENDING -> REJECTED. Every
transition is a single atomic compare-and-set, so a decided application can never be silently
re-processed, even by two administrators acting at the same moment.
"""

from app.common.enums import ApprovalStatus, UserRole
from app.common.utils import utc_now
from app.common.validators import parse_object_id
from app.core.constants import ErrorCode
from app.core.exceptions import ResourceConflictError, ResourceNotFoundError
from app.core.pagination import PaginatedResponse, PaginationParams
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.audit.models import AuditAction, AuditTargetType
from app.modules.audit.service import Actor, AuditService, RequestContext
from app.modules.responders.schemas import ResponderApplicationResponse
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository


class ResponderNotFoundError(ResourceNotFoundError):
    def __init__(self) -> None:
        super().__init__(message="Responder application not found.")


class ResponderReviewService:
    def __init__(self, users: UserRepository, audit: AuditService) -> None:
        self.users = users
        self.audit = audit

    async def list_applications(
        self,
        pagination: PaginationParams,
        approval_status: ApprovalStatus | None,
        search: str | None,
    ) -> PaginatedResponse[ResponderApplicationResponse]:
        items, total = await self.users.list_responders(
            approval_status=approval_status,
            search=search,
            skip=pagination.offset,
            limit=pagination.limit,
        )
        return PaginatedResponse.create(
            items=[ResponderApplicationResponse.from_document(u) for u in items],
            total_items=total,
            params=pagination,
        )

    async def get_application(self, responder_id: str) -> UserDocument:
        object_id = parse_object_id(responder_id)
        user = await self.users.get_by_id(object_id) if object_id else None
        if user is None or user.role != UserRole.EMERGENCY_RESPONDER:
            raise ResponderNotFoundError()
        return user

    async def approve(
        self, responder_id: str, admin: UserDocument, note: str | None, context: RequestContext
    ) -> UserDocument:
        return await self._decide(
            responder_id,
            admin,
            target=ApprovalStatus.APPROVED,
            fields={"approved_at": utc_now(), "approved_by": admin.id, "review_note": note},
            action=AuditAction.RESPONDER_APPROVED,
            metadata={"has_note": note is not None},
            context=context,
        )

    async def reject(
        self, responder_id: str, admin: UserDocument, reason: str, context: RequestContext
    ) -> UserDocument:
        return await self._decide(
            responder_id,
            admin,
            target=ApprovalStatus.REJECTED,
            fields={"rejected_at": utc_now(), "rejected_by": admin.id, "rejection_reason": reason},
            action=AuditAction.RESPONDER_REJECTED,
            metadata={"reason": reason},
            context=context,
        )

    async def _decide(
        self,
        responder_id: str,
        admin: UserDocument,
        *,
        target: ApprovalStatus,
        fields: dict[str, object],
        action: AuditAction,
        metadata: dict[str, object],
        context: RequestContext,
    ) -> UserDocument:
        current = await self.get_application(responder_id)
        updated = await self.users.transition_responder_approval(
            current.id, expected=ApprovalStatus.PENDING, target=target, fields=fields
        )
        if updated is None:
            latest = await self.get_application(responder_id)
            raise ResourceConflictError(
                message=(
                    f"This application has already been {latest.approval_status.value.lower()} "
                    "and cannot be reviewed again."
                ),
                error_code=ErrorCode.INVALID_STATE_TRANSITION,
                details={"currentStatus": latest.approval_status.value},
            )

        await self.audit.record(
            action,
            actor=Actor(user_id=admin.id, role=admin.role.value),
            target_type=AuditTargetType.USER,
            target_id=updated.id,
            metadata={"previous_status": ApprovalStatus.PENDING.value, **metadata},
            context=context,
        )
        await publish_event(
            RealtimeEvent.RESPONDER_APPROVED
            if target == ApprovalStatus.APPROVED
            else RealtimeEvent.RESPONDER_REJECTED,
            updated.id,
            {"userId": updated.id, "approvalStatus": target.value, "reviewedBy": admin.id},
            users=[updated.id],  # the applicant learns the decision without reloading
        )
        return updated
