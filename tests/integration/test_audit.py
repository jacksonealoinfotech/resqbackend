"""Audit-log creation for security-relevant events (real MongoDB)."""

from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.modules.audit.models import AuditAction
from app.modules.audit.repository import AuditLogRepository
from app.modules.audit.service import AuditService
from tests.conftest import (
    TEST_PASSWORD,
    USER_PORTAL,
    UserFactory,
    bearer,
    login,
    registration_payload,
    responder_payload,
)


async def _actions(db: AsyncDatabase[MongoDocument]) -> list[str]:
    return [doc["action"] async for doc in db.audit_logs.find().sort("created_at", 1)]


async def test_registration_and_session_events_are_audited(
    client: AsyncClient, db: AsyncDatabase[MongoDocument]
) -> None:
    await client.post(
        "/api/v1/auth/register",
        json=registration_payload(email="audit@example.com"),
        headers={"User-Agent": "pytest-agent"},
    )
    await client.post("/api/v1/auth/responder/register", json=responder_payload())
    await login(client, "audit@example.com", "Wrong!Passw0rd")
    await login(client, "ghost@example.com", "Wrong!Passw0rd")
    await login(client, "audit@example.com")
    await client.post("/api/v1/auth/logout", headers=USER_PORTAL)

    assert await _actions(db) == [
        AuditAction.USER_REGISTERED,
        AuditAction.RESPONDER_REGISTRATION_SUBMITTED,
        AuditAction.LOGIN_FAILED,
        AuditAction.LOGIN_FAILED,
        AuditAction.LOGIN_SUCCEEDED,
        AuditAction.LOGOUT,
    ]

    registered = await db.audit_logs.find_one({"action": AuditAction.USER_REGISTERED})
    assert registered is not None
    assert registered["actor_role"] == "USER"
    assert registered["target_type"] == "USER"
    assert registered["user_agent"] == "pytest-agent"
    assert registered["ip_address"] == "127.0.0.1"
    assert registered["created_at"].tzinfo is not None

    unknown = await db.audit_logs.find_one({"metadata.reason": "unknown_email"})
    assert unknown is not None
    assert "ghost@example.com" not in str(unknown)  # only a fingerprint is stored

    # No secrets anywhere in the audit trail.
    everything = str([doc async for doc in db.audit_logs.find()])
    assert TEST_PASSWORD not in everything
    assert "Wrong!Passw0rd" not in everything
    assert "$argon2" not in everything
    assert "accessToken" not in everything


async def test_review_decisions_are_audited_with_actor(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    first = await make_user(role=UserRole.EMERGENCY_RESPONDER)
    second = await make_user(role=UserRole.EMERGENCY_RESPONDER)

    await client.patch(f"/api/v1/admin/responders/{first.id_str}/approve", headers=bearer(admin))
    await client.patch(
        f"/api/v1/admin/responders/{second.id_str}/reject",
        headers=bearer(admin),
        json={"reason": "Unverifiable"},
    )

    approved = await db.audit_logs.find_one({"action": AuditAction.RESPONDER_APPROVED})
    rejected = await db.audit_logs.find_one({"action": AuditAction.RESPONDER_REJECTED})
    assert approved is not None and rejected is not None
    assert approved["actor_user_id"] == admin.id
    assert approved["actor_role"] == "ADMIN"
    assert approved["target_id"] == first.id_str
    assert approved["metadata"]["previous_status"] == "PENDING"
    assert rejected["target_id"] == second.id_str
    assert rejected["metadata"]["reason"] == "Unverifiable"


async def test_blocked_login_is_audited(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    from app.common.enums import AccountStatus

    user = await make_user(account_status=AccountStatus.SUSPENDED)
    await login(client, user.email, TEST_PASSWORD)
    entry = await db.audit_logs.find_one({"action": AuditAction.LOGIN_BLOCKED})
    assert entry is not None and entry["metadata"]["account_status"] == "SUSPENDED"


async def test_audit_service_strips_sensitive_metadata(db: AsyncDatabase[MongoDocument]) -> None:
    await AuditService(AuditLogRepository(db)).record(
        AuditAction.LOGIN_SUCCEEDED,
        metadata={
            "password": "x",
            "refresh_token": "y",
            "client_secret": "z",
            "password_hash": "h",
            "kept": "ok",
        },
    )
    entry = await db.audit_logs.find_one()
    assert entry is not None and entry["metadata"] == {"kept": "ok"}
