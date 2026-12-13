"""Reusable audit service. Every module records security-relevant actions through `record`."""

import hashlib
from dataclasses import dataclass
from typing import Any

from bson import ObjectId
from fastapi import Request

from app.common.validators import normalize_email
from app.core.logging import get_logger
from app.modules.audit.models import AuditAction, AuditLogDocument, AuditTargetType
from app.modules.audit.repository import AuditLogRepository

logger = get_logger("audit_service")

_MAX_USER_AGENT_LENGTH = 512
# Defence in depth: metadata keys that must never be persisted, whatever a caller passes.
_FORBIDDEN_KEY_FRAGMENTS = ("password", "token", "secret", "hash", "authorization", "cookie")


@dataclass(frozen=True, slots=True)
class RequestContext:
    """Client details captured for audit entries."""

    ip_address: str | None = None
    user_agent: str | None = None

    @classmethod
    def from_request(cls, request: Request) -> "RequestContext":
        user_agent = request.headers.get("user-agent")
        return cls(
            # The ASGI client address; behind a proxy uvicorn's --proxy-headers sets it from
            # trusted X-Forwarded-For. Raw forwarding headers are not trusted here.
            ip_address=request.client.host if request.client else None,
            user_agent=user_agent[:_MAX_USER_AGENT_LENGTH] if user_agent else None,
        )


SYSTEM_CONTEXT = RequestContext()


@dataclass(frozen=True, slots=True)
class Actor:
    """Who performed the action. Both fields are None for anonymous/system actions."""

    user_id: ObjectId | None = None
    role: str | None = None


ANONYMOUS = Actor()


def email_fingerprint(email: str) -> str:
    """Pseudonymous identifier for an attempted email (e.g. failed logins for unknown accounts),
    allowing brute-force correlation without storing the raw value."""
    return hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()[:24]


def _sanitize(metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in metadata.items()
        if not any(fragment in key.lower() for fragment in _FORBIDDEN_KEY_FRAGMENTS)
    }


class AuditService:
    """Writes audit entries.

    Recording is best-effort: a failed audit write is logged loudly but does not fail the user's
    request (an audit outage must not lock everyone out of login). Revisit if a module requires
    strict audit-or-fail semantics.
    """

    def __init__(self, repository: AuditLogRepository) -> None:
        self.repository = repository

    async def record(
        self,
        action: AuditAction,
        *,
        actor: Actor = ANONYMOUS,
        target_type: AuditTargetType | None = None,
        target_id: ObjectId | str | None = None,
        metadata: dict[str, Any] | None = None,
        context: RequestContext = SYSTEM_CONTEXT,
    ) -> None:
        entry = AuditLogDocument(
            actor_user_id=actor.user_id,
            actor_role=actor.role,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            metadata=_sanitize(metadata or {}),
            ip_address=context.ip_address,
            user_agent=context.user_agent,
        )
        try:
            await self.repository.insert(entry)
        except Exception as err:
            logger.error("audit_write_failed", action=action.value, error=type(err).__name__)
