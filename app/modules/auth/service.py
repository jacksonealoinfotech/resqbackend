"""Authentication service: registration, login, refresh-token rotation, logout, password change."""

from dataclasses import dataclass

from app.common.enums import AccountStatus, ApprovalStatus, ClientPortal, UserRole
from app.common.utils import utc_now
from app.core.constants import ErrorCode
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.logging import get_logger
from app.core.security import (
    hash_password,
    hash_token,
    password_needs_rehash,
    verify_password,
    verify_password_dummy,
)
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.audit.models import AuditAction, AuditTargetType
from app.modules.audit.service import (
    ANONYMOUS,
    Actor,
    AuditService,
    RequestContext,
    email_fingerprint,
)
from app.modules.auth.models import RevocationReason
from app.modules.auth.policies import evaluate_account_status, portal_allows
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas import (
    AuthSessionResponse,
    LoginRequest,
    PasswordChangeRequest,
    RegisterRequest,
    ResponderRegisterRequest,
)
from app.modules.auth.tokens import IssuedTokens, issue_tokens
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import AuthUserResponse

logger = get_logger("auth_service")

INVALID_CREDENTIALS_MESSAGE = "Invalid email or password."
INVALID_SESSION_MESSAGE = "Your session is invalid or has expired. Please sign in again."
PORTAL_DENIED_MESSAGE = "This account cannot sign in to this application."


def actor_of(user: UserDocument) -> Actor:
    return Actor(user_id=user.id, role=user.role.value)


@dataclass(frozen=True, slots=True)
class SessionResult:
    """A session response plus the raw refresh token for the HttpOnly cookie."""

    body: AuthSessionResponse
    raw_refresh_token: str


class AuthService:
    def __init__(
        self,
        auth_repo: AuthRepository,
        user_repo: UserRepository,
        audit: AuditService,
    ) -> None:
        self.auth_repo = auth_repo
        self.user_repo = user_repo
        self.audit = audit

    # --- Registration -----------------------------------------------------------------------

    async def register_user(self, data: RegisterRequest, context: RequestContext) -> UserDocument:
        """Public registration: always creates an ACTIVE account with the USER role."""
        user = await self.user_repo.create(
            UserDocument(
                full_name=data.full_name,
                email=data.email,
                phone=data.phone,
                password_hash=hash_password(data.password),
                role=UserRole.USER,
                account_status=AccountStatus.ACTIVE,
                approval_status=ApprovalStatus.NOT_REQUIRED,
            )
        )
        await self.audit.record(
            AuditAction.USER_REGISTERED,
            actor=actor_of(user),
            target_type=AuditTargetType.USER,
            target_id=user.id,
            context=context,
        )
        logger.info("user_registered", user_id=user.id_str)
        await publish_event(RealtimeEvent.USER_REGISTERED, user.id, _user_payload(user))
        return user

    async def register_responder(
        self, data: ResponderRegisterRequest, context: RequestContext
    ) -> UserDocument:
        """Responder application: the account exists but has no responder access until approved."""
        user = await self.user_repo.create(
            UserDocument(
                full_name=data.full_name,
                email=data.email,
                phone=data.phone,
                password_hash=hash_password(data.password),
                role=UserRole.EMERGENCY_RESPONDER,
                account_status=AccountStatus.ACTIVE,
                approval_status=ApprovalStatus.PENDING,
                organization_name=data.organization_name,
                designation=data.designation,
                address=data.address,
            )
        )
        await self.audit.record(
            AuditAction.RESPONDER_REGISTRATION_SUBMITTED,
            actor=actor_of(user),
            target_type=AuditTargetType.USER,
            target_id=user.id,
            metadata={"organization_name": data.organization_name},
            context=context,
        )
        logger.info("responder_application_submitted", user_id=user.id_str)
        await publish_event(RealtimeEvent.RESPONDER_APPLIED, user.id, _user_payload(user))
        return user

    # --- Sessions ---------------------------------------------------------------------------

    async def _open_session(
        self, user: UserDocument, family_id: str | None = None
    ) -> SessionResult:
        issued: IssuedTokens = issue_tokens(user, family_id=family_id)
        await self.auth_repo.insert(issued.refresh_document)
        return SessionResult(
            body=AuthSessionResponse(
                user=AuthUserResponse.from_document(user), tokens=issued.access
            ),
            raw_refresh_token=issued.raw_refresh_token,
        )

    async def login(
        self, data: LoginRequest, portal: ClientPortal, context: RequestContext
    ) -> SessionResult:
        """Authenticate with email and password.

        Pending and rejected responders can sign in (to see their application status) but every
        protected endpoint still refuses them. INACTIVE/SUSPENDED accounts cannot sign in at all.
        """
        user = await self.user_repo.get_by_email(data.email)
        if user is None:
            verify_password_dummy()  # equalize timing so unknown emails are not detectable
            await self.audit.record(
                AuditAction.LOGIN_FAILED,
                metadata={
                    "reason": "unknown_email",
                    "email_fingerprint": email_fingerprint(data.email),
                },
                context=context,
            )
            raise AuthenticationError(INVALID_CREDENTIALS_MESSAGE)

        if not verify_password(data.password, user.password_hash):
            await self.audit.record(
                AuditAction.LOGIN_FAILED,
                target_type=AuditTargetType.USER,
                target_id=user.id,
                metadata={"reason": "invalid_password"},
                context=context,
            )
            raise AuthenticationError(INVALID_CREDENTIALS_MESSAGE)

        # Account status is revealed only after the correct password was supplied.
        status_decision = evaluate_account_status(user)
        if not status_decision.granted:
            await self.audit.record(
                AuditAction.LOGIN_BLOCKED,
                actor=actor_of(user),
                target_type=AuditTargetType.USER,
                target_id=user.id,
                metadata={"account_status": user.account_status.value},
                context=context,
            )
            raise PermissionDeniedError(
                message=status_decision.message or "Account is not active.",
                error_code=status_decision.error_code or ErrorCode.ACCOUNT_NOT_ACTIVE,
            )

        # Each web app admits only its own roles (admin app: ADMIN; user app: USER/RESPONDER).
        if not portal_allows(portal, user):
            await self.audit.record(
                AuditAction.LOGIN_BLOCKED,
                actor=actor_of(user),
                target_type=AuditTargetType.USER,
                target_id=user.id,
                metadata={"reason": "portal_mismatch", "portal": portal.value},
                context=context,
            )
            raise PermissionDeniedError(
                message=PORTAL_DENIED_MESSAGE, error_code=ErrorCode.PORTAL_ACCESS_DENIED
            )

        if password_needs_rehash(user.password_hash):
            await self.user_repo.update_password_hash(user.id, hash_password(data.password))

        await self.user_repo.record_login(user.id)
        user.last_login_at = utc_now()
        session = await self._open_session(user)
        await self.audit.record(
            AuditAction.LOGIN_SUCCEEDED,
            actor=actor_of(user),
            target_type=AuditTargetType.USER,
            target_id=user.id,
            metadata={"approval_status": user.approval_status.value, "portal": portal.value},
            context=context,
        )
        return session

    async def refresh(
        self, raw_refresh_token: str | None, portal: ClientPortal, context: RequestContext
    ) -> SessionResult:
        """Rotate the refresh token. Reuse of a rotated token revokes the whole token family."""
        if not raw_refresh_token:
            raise AuthenticationError(INVALID_SESSION_MESSAGE)

        token_hash = hash_token(raw_refresh_token)
        consumed = await self.auth_repo.consume(token_hash)
        if consumed is None:
            existing = await self.auth_repo.get_by_hash(token_hash)
            if existing is not None and existing.revocation_reason is RevocationReason.ROTATED:
                # A token that was already exchanged was replayed: assume theft and terminate the
                # session family. Tokens revoked by logout or family revocation are simply invalid.
                await self.auth_repo.revoke_family(existing.family_id)
                await self.audit.record(
                    AuditAction.REFRESH_TOKEN_REUSE_DETECTED,
                    target_type=AuditTargetType.USER,
                    target_id=existing.user_id,
                    metadata={"family_id": existing.family_id},
                    context=context,
                )
                logger.warning("refresh_token_reuse_detected", user_id=str(existing.user_id))
            raise AuthenticationError(INVALID_SESSION_MESSAGE)

        if consumed.expires_at <= utc_now():
            raise AuthenticationError(INVALID_SESSION_MESSAGE)

        user = await self.user_repo.get_by_id(consumed.user_id)
        if (
            user is None
            or not evaluate_account_status(user).granted
            or not portal_allows(portal, user)
        ):
            await self.auth_repo.revoke_family(consumed.family_id)
            raise AuthenticationError(INVALID_SESSION_MESSAGE)

        return await self._open_session(user, family_id=consumed.family_id)

    async def logout(self, raw_refresh_token: str | None, context: RequestContext) -> None:
        """Revoke the presented refresh token's whole family (this browser session)."""
        if not raw_refresh_token:
            return
        token = await self.auth_repo.get_by_hash(hash_token(raw_refresh_token))
        if token is None:
            return
        revoked = await self.auth_repo.revoke_family(token.family_id)
        user = await self.user_repo.get_by_id(token.user_id)
        await self.audit.record(
            AuditAction.LOGOUT,
            actor=actor_of(user) if user else ANONYMOUS,
            target_type=AuditTargetType.USER,
            target_id=token.user_id,
            metadata={"revoked_tokens": revoked},
            context=context,
        )

    async def change_password(
        self, user: UserDocument, data: PasswordChangeRequest, context: RequestContext
    ) -> None:
        """Change password and revoke every refresh token of the account (all sessions)."""
        if not verify_password(data.current_password, user.password_hash):
            raise AuthenticationError("Current password is incorrect.")
        await self.user_repo.update_password_hash(user.id, hash_password(data.new_password))
        revoked = await self.auth_repo.revoke_user_tokens(user.id)
        await self.audit.record(
            AuditAction.PASSWORD_CHANGED,
            actor=actor_of(user),
            target_type=AuditTargetType.USER,
            target_id=user.id,
            metadata={"revoked_tokens": revoked},
            context=context,
        )


def _user_payload(user: UserDocument) -> dict[str, object]:
    return {
        "userId": user.id,
        "fullName": user.full_name,
        "role": user.role.value,
        "accountStatus": user.account_status.value,
        "approvalStatus": user.approval_status.value,
    }
