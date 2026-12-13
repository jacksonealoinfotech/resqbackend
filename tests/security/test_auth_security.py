"""Security tests: privilege escalation, blocked accounts, token forgery, secret leakage."""

import jwt
import pytest
from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.core.config import get_settings
from tests.conftest import UserFactory, bearer, login, registration_payload


@pytest.mark.parametrize("status", [AccountStatus.SUSPENDED, AccountStatus.INACTIVE])
async def test_blocked_accounts_cannot_sign_in_or_use_existing_tokens(
    client: AsyncClient, make_user: UserFactory, status: AccountStatus
) -> None:
    user = await make_user(email=f"{status.value.lower()}@example.com", account_status=status)

    signed_in = await login(client, user.email)
    assert signed_in.status_code == 403
    assert signed_in.json()["error"]["code"] == "ACCOUNT_NOT_ACTIVE"
    assert "set-cookie" not in signed_in.headers

    # A token issued before the suspension is useless: status is re-checked on every request.
    for path in ("/api/v1/auth/me", "/api/v1/users/me", "/api/v1/__test__/user-only"):
        resp = await client.get(path, headers=bearer(user))
        assert resp.status_code == 403, path
        assert resp.json()["error"]["code"] == "ACCOUNT_NOT_ACTIVE"


async def test_suspended_admin_loses_admin_access(
    client: AsyncClient, make_user: UserFactory
) -> None:
    admin = await make_user(role=UserRole.ADMIN, account_status=AccountStatus.SUSPENDED)
    resp = await client.get("/api/v1/admin/responders", headers=bearer(admin))
    assert resp.status_code == 403


async def test_role_claim_in_token_is_not_trusted(
    client: AsyncClient, make_user: UserFactory
) -> None:
    """A validly-signed token whose role claim says ADMIN grants nothing to a USER account."""
    user = await make_user(role=UserRole.USER)
    forged_role = bearer(user, roles=["ADMIN"])
    resp = await client.get("/api/v1/admin/responders", headers=forged_role)
    assert resp.status_code == 403


async def test_role_guards_are_exclusive(client: AsyncClient, make_user: UserFactory) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    user = await make_user(role=UserRole.USER)
    responder = await make_user(
        role=UserRole.EMERGENCY_RESPONDER, approval_status=ApprovalStatus.APPROVED
    )
    expectations = {
        "/api/v1/__test__/admin-only": {admin.id: 200, user.id: 403, responder.id: 403},
        "/api/v1/__test__/user-only": {admin.id: 403, user.id: 200, responder.id: 403},
        "/api/v1/__test__/responder-only": {admin.id: 403, user.id: 403, responder.id: 200},
    }
    for path, by_user in expectations.items():
        for principal in (admin, user, responder):
            resp = await client.get(path, headers=bearer(principal))
            assert resp.status_code == by_user[principal.id], (path, principal.role)


async def test_unsigned_and_wrongly_signed_tokens_rejected(
    client: AsyncClient, make_user: UserFactory
) -> None:
    user = await make_user(role=UserRole.ADMIN)
    settings = get_settings()
    claims = {
        "sub": user.id_str,
        "roles": ["ADMIN"],
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "exp": 9999999999,
    }
    unsigned = jwt.encode(claims, key=None, algorithm="none")
    wrong_key = jwt.encode(claims, "x" * 64, algorithm="HS256")
    for token in (unsigned, wrong_key):
        resp = await client.get(
            "/api/v1/admin/responders", headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 401


async def test_profile_update_cannot_change_role_or_status(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    user = await make_user(role=UserRole.USER)
    for field, value in (("role", "ADMIN"), ("accountStatus", "ACTIVE"), ("email", "x@y.io")):
        resp = await client.patch("/api/v1/users/me", headers=bearer(user), json={field: value})
        assert resp.status_code == 422, field

    stored = await db.users.find_one({"_id": user.id})
    assert stored is not None and stored["role"] == "USER"


async def test_password_hashes_never_returned(client: AsyncClient, make_user: UserFactory) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    responder = await make_user(role=UserRole.EMERGENCY_RESPONDER)
    registered = await client.post("/api/v1/auth/register", json=registration_payload())
    signed_in = await login(client, admin.email, portal="admin")
    responses = [
        registered,
        signed_in,
        await client.get("/api/v1/auth/me", headers=bearer(admin)),
        await client.get("/api/v1/users/me", headers=bearer(admin)),
        await client.get("/api/v1/admin/responders", headers=bearer(admin)),
        await client.get(f"/api/v1/admin/responders/{responder.id_str}", headers=bearer(admin)),
    ]
    for resp in responses:
        assert resp.status_code in (200, 201)
        text = resp.text.lower()
        assert "password" not in text
        assert "$argon2" not in text


async def test_internal_errors_do_not_leak_details(client: AsyncClient) -> None:
    resp = await client.get(
        "/api/v1/auth/me", headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.e30.x"}
    )
    assert resp.status_code == 401
    error = resp.json()["error"]
    assert set(error) == {"code", "message", "details", "requestId"}
    assert "signature" not in error["message"].lower()
