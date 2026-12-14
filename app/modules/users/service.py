"""User domain service (self-service profile operations).

Administrative user management lives in `admin_service.py`.
"""

from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.audit.models import AuditAction, AuditTargetType
from app.modules.audit.service import Actor, AuditService, RequestContext
from app.modules.users.exceptions import UserNotFoundError
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import UserProfileUpdateRequest


class UserService:
    def __init__(self, repository: UserRepository, audit: AuditService) -> None:
        self.repository = repository
        self.audit = audit

    async def update_profile(
        self, user: UserDocument, data: UserProfileUpdateRequest, context: RequestContext
    ) -> UserDocument:
        changes = data.model_dump(exclude_unset=True, exclude_none=True)
        if not changes:
            return user
        updated = await self.repository.update_fields(user.id, changes)
        if updated is None:
            raise UserNotFoundError()
        await self.audit.record(
            AuditAction.PROFILE_UPDATED,
            actor=Actor(user_id=user.id, role=user.role.value),
            target_type=AuditTargetType.USER,
            target_id=user.id,
            metadata={"fields": sorted(changes)},
            context=context,
        )
        await publish_event(
            RealtimeEvent.USER_UPDATED,
            updated.id,
            {"userId": updated.id, "fields": sorted(changes)},
            users=[updated.id],  # other tabs/devices of the same user refresh too
        )
        return updated
