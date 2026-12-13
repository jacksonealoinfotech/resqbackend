"""Initial admin provisioning and MongoDB index guarantees (real MongoDB)."""

from typing import Any

import pytest
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.core.exceptions import ResourceConflictError, ValidationError
from app.modules.users.exceptions import EmailAlreadyRegisteredError
from app.modules.users.provisioning import provision_admin

ADMIN: dict[str, Any] = {
    "email": "Root@SafeRoad.example",
    "full_name": "Initial Admin",
    "phone": "+15550001111",
    "password": "Adm1n!Secure#Pass",
}


async def test_provision_admin_creates_audited_admin(db: AsyncDatabase[MongoDocument]) -> None:
    admin = await provision_admin(db, **ADMIN)

    assert admin.role == UserRole.ADMIN
    assert admin.approval_status == ApprovalStatus.NOT_REQUIRED
    assert admin.email == "root@saferoad.example"
    assert admin.password_hash.startswith("$argon2id$")
    entry = await db.audit_logs.find_one({"action": "ADMIN_PROVISIONED"})
    assert entry is not None and entry["target_id"] == admin.id_str


async def test_provisioning_is_not_repeatable_by_default(db: AsyncDatabase[MongoDocument]) -> None:
    await provision_admin(db, **ADMIN)

    with pytest.raises(ResourceConflictError, match="already exists"):
        await provision_admin(db, **{**ADMIN, "email": "second@saferoad.example"})

    with pytest.raises(EmailAlreadyRegisteredError):
        await provision_admin(db, **ADMIN, allow_additional=True)

    second = await provision_admin(
        db, **{**ADMIN, "email": "second@saferoad.example"}, allow_additional=True
    )
    assert second.role == UserRole.ADMIN
    assert await db.users.count_documents({"role": "ADMIN"}) == 2


async def test_provisioning_enforces_password_policy(db: AsyncDatabase[MongoDocument]) -> None:
    with pytest.raises(ValidationError, match="special character"):
        await provision_admin(db, **{**ADMIN, "password": "NoSpecial123"})
    assert await db.users.count_documents({}) == 0


async def test_indexes_exist(db: AsyncDatabase[MongoDocument]) -> None:
    user_indexes = await db.users.index_information()
    assert user_indexes["uq_users_email"]["unique"] is True
    for name in ("ix_users_role", "ix_users_account_status", "ix_users_approval_status"):
        assert name in user_indexes

    token_indexes = await db.refresh_tokens.index_information()
    assert token_indexes["ttl_refresh_tokens"]["expireAfterSeconds"] == 0
    assert token_indexes["uq_refresh_tokens_hash"]["unique"] is True

    assert "ix_audit_created" in await db.audit_logs.index_information()
