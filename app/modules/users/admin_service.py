"""Administrator user management: list, inspect, edit, block/unblock, reset password.

Blocking sets account_status to SUSPENDED. Because every request reloads the account, a blocked
user loses API access immediately; their refresh tokens are also revoked so no session survives.
Every change is written to the audit log.
"""

import asyncio
from typing import Any

from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.common.validators import parse_object_id
from app.core.constants import ErrorCode
from app.core.exceptions import BadRequestError, PermissionDeniedError, ResourceConflictError
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.security import hash_password
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.audit.models import AuditAction, AuditTargetType
from app.modules.audit.service import Actor, AuditService, RequestContext
from app.modules.auth.repository import AuthRepository
from app.modules.detection.repository import DetectionRepository
from app.modules.users.exceptions import UserNotFoundError
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import (
    AdminUserDetailResponse,
    AdminUserResponse,
    AdminUserUpdateRequest,
    UserActivity,
    UserStatsResponse,
)

RESPONDER_ONLY_FIELDS = frozenset({"organization_name", "designation", "address"})


class AdminUserService:
    def __init__(
        self,
        users: UserRepository,
        tokens: AuthRepository,
        audit: AuditService,
        db: AsyncDatabase[MongoDocument],
    ) -> None:
        self.users = users
        self.tokens = tokens
        self.audit = audit
        self.db = db

    # ------------------------------------------------------------------ reads

    async def list_users(
        self,
        pagination: PaginationParams,
        *,
        role: UserRole | None,
        account_status: AccountStatus | None,
        approval_status: ApprovalStatus | None,
        search: str | None,
        sort: str,
    ) -> PaginatedResponse[AdminUserResponse]:
        items, total = await self.users.list_users(
            role=role,
            account_status=account_status,
            approval_status=approval_status,
            search=search,
            sort=sort,
            skip=pagination.offset,
            limit=pagination.limit,
        )
        return PaginatedResponse.create(
            [AdminUserResponse.from_document(u) for u in items], total, pagination
        )

    async def get_user(self, user_id: str) -> UserDocument:
        object_id = parse_object_id(user_id)
        user = await self.users.get_by_id(object_id) if object_id else None
        if user is None:
            raise UserNotFoundError(user_id)
        return user

    async def get_detail(self, user_id: str) -> AdminUserDetailResponse:
        user = await self.get_user(user_id)
        videos, checks = await asyncio.gather(
            self.db["videos"].count_documents({"owner_id": user.id}),
            DetectionRepository(self.db).summary({"user_id": user.id}),
        )
        activity = UserActivity(
            videos_uploaded=videos,
            detection_checks=checks.get("total_checks", 0),
            completed_checks=checks.get("completed", 0),
            failed_checks=checks.get("failed", 0),
            accidents_detected=checks.get("accidents_detected", 0),
            last_check_at=checks.get("last_completed_at"),
        )
        return AdminUserDetailResponse.model_validate(
            {**AdminUserResponse.from_document(user).model_dump(), "activity": activity}
        )

    async def stats(self) -> UserStatsResponse:
        return UserStatsResponse.model_validate(await self.users.stats())

    # ------------------------------------------------------------------ writes

    async def update_user(
        self,
        user_id: str,
        data: AdminUserUpdateRequest,
        admin: UserDocument,
        context: RequestContext,
    ) -> UserDocument:
        user = await self.get_user(user_id)
        changes: dict[str, Any] = data.model_dump(exclude_unset=True, exclude_none=True)
        if not changes:
            return user
        responder_fields = RESPONDER_ONLY_FIELDS & changes.keys()
        if responder_fields and user.role != UserRole.EMERGENCY_RESPONDER:
            raise BadRequestError(
                f"{', '.join(sorted(responder_fields))} can only be set on responder accounts."
            )
        changes = {k: v for k, v in changes.items() if getattr(user, k) != v}
        if not changes:
            return user
        updated = await self.users.update_profile_fields(user.id, changes)
        if updated is None:
            raise UserNotFoundError(user_id)
        await self._audit(
            AuditAction.USER_UPDATED_BY_ADMIN,
            admin,
            updated,
            {"fields": sorted(changes)},
            context,
            RealtimeEvent.USER_UPDATED,
        )
        return updated

    async def block_user(
        self, user_id: str, reason: str, admin: UserDocument, context: RequestContext
    ) -> UserDocument:
        user = await self.get_user(user_id)
        # The acting admin is active and cannot block themselves, so at least one active
        # administrator always remains.
        if user.id == admin.id:
            raise PermissionDeniedError("You cannot block your own account.")

        updated = await self.users.set_account_status(
            user.id,
            target=AccountStatus.SUSPENDED,
            unless=AccountStatus.SUSPENDED,
            fields={"blocked_at": utc_now(), "blocked_by": admin.id, "block_reason": reason},
        )
        if updated is None:
            raise ResourceConflictError(
                "This user is already blocked.", error_code=ErrorCode.INVALID_STATE_TRANSITION
            )
        revoked = await self.tokens.revoke_user_tokens(user.id)
        await self._audit(
            AuditAction.ACCOUNT_STATUS_CHANGED,
            admin,
            updated,
            {
                "previous_status": user.account_status.value,
                "new_status": AccountStatus.SUSPENDED.value,
                "reason": reason,
                "sessions_revoked": revoked,
            },
            context,
            RealtimeEvent.USER_BLOCKED,
        )
        return updated

    async def unblock_user(
        self, user_id: str, admin: UserDocument, context: RequestContext
    ) -> UserDocument:
        user = await self.get_user(user_id)
        updated = await self.users.set_account_status(
            user.id,
            target=AccountStatus.ACTIVE,
            unless=AccountStatus.ACTIVE,
            fields={"unblocked_at": utc_now(), "unblocked_by": admin.id},
        )
        if updated is None:
            raise ResourceConflictError(
                "This user is not blocked.", error_code=ErrorCode.INVALID_STATE_TRANSITION
            )
        await self._audit(
            AuditAction.ACCOUNT_STATUS_CHANGED,
            admin,
            updated,
            {"previous_status": user.account_status.value, "new_status": "ACTIVE"},
            context,
            RealtimeEvent.USER_UNBLOCKED,
        )
        return updated

    async def reset_password(
        self, user_id: str, new_password: str, admin: UserDocument, context: RequestContext
    ) -> UserDocument:
        user = await self.get_user(user_id)
        await self.users.update_password_hash(user.id, hash_password(new_password))
        revoked = await self.tokens.revoke_user_tokens(user.id)
        await self._audit(
            AuditAction.PASSWORD_RESET_BY_ADMIN,
            admin,
            user,
            {"sessions_revoked": revoked},
            context,
            RealtimeEvent.USER_PASSWORD_RESET,
        )
        return await self.get_user(user_id)

    async def _audit(
        self,
        action: AuditAction,
        admin: UserDocument,
        target: UserDocument,
        metadata: dict[str, Any],
        context: RequestContext,
        event: RealtimeEvent,
    ) -> None:
        await self.audit.record(
            action,
            actor=Actor(user_id=admin.id, role=admin.role.value),
            target_type=AuditTargetType.USER,
            target_id=target.id,
            metadata=metadata,
            context=context,
        )
        await publish_event(
            event,
            target.id,
            {
                "userId": target.id,
                "accountStatus": target.account_status.value,
                "changedBy": admin.id,
                **{k: v for k, v in metadata.items() if k in {"fields", "reason"}},
            },
            users=[target.id],  # the affected user's own socket refreshes their profile
        )
