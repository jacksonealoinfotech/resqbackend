"""Controlled creation of ADMIN accounts (used by `scripts/create_admin.py`).

Administrators can never be created through the public API. This function is only reachable
from the operator CLI, which reads credentials from the environment or an interactive prompt.
"""

from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.common.validators import normalize_email, normalize_phone, validate_password_strength
from app.core.exceptions import ResourceConflictError, ValidationError
from app.core.security import hash_password
from app.modules.audit.models import AuditAction, AuditTargetType
from app.modules.audit.repository import AuditLogRepository
from app.modules.audit.service import AuditService, RequestContext
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository


async def provision_admin(
    db: AsyncDatabase[MongoDocument],
    *,
    email: str,
    full_name: str,
    phone: str,
    password: str,
    allow_additional: bool = False,
) -> UserDocument:
    """Create an ADMIN account.

    Refuses (ResourceConflictError) if the email is already registered, or if any administrator
    already exists and `allow_additional` is False, so re-running provisioning is always safe.
    """
    full_name = full_name.strip()
    if not 2 <= len(full_name) <= 120:
        raise ValidationError("Full name must be between 2 and 120 characters.")
    try:
        normalized_phone = normalize_phone(phone)
        validate_password_strength(password)
    except ValueError as err:
        raise ValidationError(str(err)) from None

    users = UserRepository(db)
    if not allow_additional and await users.exists_with_role(UserRole.ADMIN):
        raise ResourceConflictError(
            "An administrator already exists. Use --allow-additional to create another one."
        )

    admin = await users.create(  # raises EmailAlreadyRegisteredError on duplicates
        UserDocument(
            full_name=full_name,
            email=normalize_email(email),
            phone=normalized_phone,
            password_hash=hash_password(password),
            role=UserRole.ADMIN,
            account_status=AccountStatus.ACTIVE,
            approval_status=ApprovalStatus.NOT_REQUIRED,
            is_email_verified=True,
        )
    )
    await AuditService(AuditLogRepository(db)).record(
        AuditAction.ADMIN_PROVISIONED,
        target_type=AuditTargetType.USER,
        target_id=admin.id,
        metadata={"channel": "cli"},
        context=RequestContext(),
    )
    return admin
