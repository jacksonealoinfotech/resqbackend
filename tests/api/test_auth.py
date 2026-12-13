"""API tests for registration, login, session rotation, logout and /auth/me (real MongoDB)."""

from datetime import timedelta

from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.core.config import get_settings
from app.core.security import create_access_token
from tests.conftest import (
    TEST_PASSWORD,
    USER_PORTAL,
    UserFactory,
    bearer,
    login,
    registration_payload,
)

REFRESH_COOKIE = f"{get_settings().REFRESH_COOKIE_NAME}_user"


# --- Registration ---------------------------------------------------------------------------


async def test_register_user_success(client: AsyncClient, db: AsyncDatabase[MongoDocument]) -> None:
    payload = registration_payload(email="  Asha.Kumar@Example.COM ")
    resp = await client.post("/api/v1/auth/register", json=payload)

    assert resp.status_code == 201
    body = resp.json()
    data = body["data"]
    assert data["email"] == "asha.kumar@example.com"  # normalized
    assert data["role"] == "USER"
    assert data["accountStatus"] == "ACTIVE"
    assert data["approvalStatus"] == "NOT_REQUIRED"
    assert data["phone"] == "+919876543210"  # separators stripped
    assert "password" not in str(body).lower()
    assert "tokens" not in data  # registration does not sign the user in

    stored = await db.users.find_one({"email": "asha.kumar@example.com"})
    assert stored is not None
    assert stored["password_hash"].startswith("$argon2id$")
    assert TEST_PASSWORD not in str(stored)


async def test_register_duplicate_email_conflict(client: AsyncClient) -> None:
    first = await client.post("/api/v1/auth/register", json=registration_payload(email="dup@x.io"))
    assert first.status_code == 201

    # Same address in different case is the same account.
    second = await client.post("/api/v1/auth/register", json=registration_payload(email="DUP@X.io"))
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "EMAIL_ALREADY_REGISTERED"


async def test_register_rejects_weak_password_mismatch_and_bad_phone(client: AsyncClient) -> None:
    weak = await client.post(
        "/api/v1/auth/register",
        json=registration_payload(password="password", confirmPassword="password"),
    )
    assert weak.status_code == 422

    mismatch = await client.post(
        "/api/v1/auth/register", json=registration_payload(confirmPassword="Different!Pass1")
    )
    assert mismatch.status_code == 422
    assert "do not match" in str(mismatch.json()["error"]["details"])

    bad_phone = await client.post("/api/v1/auth/register", json=registration_payload(phone="12ab"))
    assert bad_phone.status_code == 422

    bad_email = await client.post(
        "/api/v1/auth/register", json=registration_payload(email="not-an-email")
    )
    assert bad_email.status_code == 422


async def test_public_registration_cannot_choose_admin_role(
    client: AsyncClient, db: AsyncDatabase[MongoDocument]
) -> None:
    for field, value in (
        ("role", "ADMIN"),
        ("approvalStatus", "APPROVED"),
        ("accountStatus", "ACTIVE"),
        ("role", "EMERGENCY_RESPONDER"),
    ):
        payload = registration_payload(email=f"escalate_{field}_{value}@x.io".lower())
        payload[field] = value
        resp = await client.post("/api/v1/auth/register", json=payload)
        assert resp.status_code == 422, (field, value)

    assert await db.users.count_documents({"role": UserRole.ADMIN.value}) == 0
    assert await db.users.count_documents({}) == 0


# --- Login & session ------------------------------------------------------------------------


async def test_login_success_sets_httponly_refresh_cookie(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    user = await make_user(email="login@example.com")
    resp = await login(client, "LOGIN@example.com")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["user"]["id"] == user.id_str
    assert data["user"]["role"] == "USER"
    assert data["user"]["accessGranted"] is True
    assert "dashboard:view" in data["user"]["permissions"]
    assert data["tokens"]["accessToken"]
    assert data["tokens"]["expiresIn"] == get_settings().ACCESS_TOKEN_EXPIRE_MINUTES * 60
    assert "refreshToken" not in data["tokens"]  # refresh token is cookie-only

    cookie_header = resp.headers["set-cookie"]
    assert f"{REFRESH_COOKIE}=" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "Path=/api/v1/auth" in cookie_header
    assert "samesite=lax" in cookie_header.lower()

    stored = await db.users.find_one({"_id": user.id})
    assert stored is not None and stored["last_login_at"] is not None


async def test_login_invalid_password_and_unknown_email_are_indistinguishable(
    client: AsyncClient, make_user: UserFactory
) -> None:
    await make_user(email="known@example.com")
    wrong_password = await login(client, "known@example.com", "Wrong!Passw0rd")
    unknown_email = await login(client, "nobody@example.com", "Wrong!Passw0rd")

    for resp in (wrong_password, unknown_email):
        assert resp.status_code == 401
        assert resp.json()["error"]["message"] == "Invalid email or password."
        assert "set-cookie" not in resp.headers


async def test_me_requires_valid_token(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user()

    ok = await client.get("/api/v1/auth/me", headers=bearer(user))
    assert ok.status_code == 200
    assert ok.json()["data"]["email"] == user.email

    missing = await client.get("/api/v1/auth/me")
    assert missing.status_code == 401

    garbage = await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer not.a.jwt"})
    assert garbage.status_code == 401
    assert garbage.json()["error"]["message"] == "Invalid authentication token."


async def test_expired_token_is_rejected(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user()
    token = create_access_token(
        subject=user.id_str, roles=[user.role.value], expires_delta=timedelta(seconds=-5)
    )
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "AUTHENTICATION_FAILED"


async def test_token_for_deleted_account_is_rejected(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    user = await make_user()
    headers = bearer(user)
    await db.users.delete_one({"_id": user.id})
    resp = await client.get("/api/v1/auth/me", headers=headers)
    assert resp.status_code == 401


async def test_refresh_rotates_cookie_and_detects_reuse(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    user = await make_user(email="rotate@example.com")
    first = await login(client, "rotate@example.com")
    original_cookie = first.cookies[REFRESH_COOKIE]

    rotated = await client.post("/api/v1/auth/refresh", headers=USER_PORTAL)
    assert rotated.status_code == 200
    assert rotated.json()["data"]["user"]["id"] == user.id_str
    new_cookie = rotated.cookies[REFRESH_COOKIE]
    assert new_cookie != original_cookie

    # Replaying the rotated (revoked) token is treated as theft: the family is revoked.
    client.cookies.set(REFRESH_COOKIE, original_cookie, path="/api/v1/auth")
    replay = await client.post("/api/v1/auth/refresh", headers=USER_PORTAL)
    assert replay.status_code == 401
    assert 'saferoad_refresh_user=""' in replay.headers["set-cookie"]  # cookie cleared

    client.cookies.set(REFRESH_COOKIE, new_cookie, path="/api/v1/auth")
    after_reuse = await client.post("/api/v1/auth/refresh", headers=USER_PORTAL)
    assert after_reuse.status_code == 401
    assert await db.refresh_tokens.count_documents({"is_revoked": False}) == 0
    assert await db.audit_logs.count_documents({"action": "REFRESH_TOKEN_REUSE_DETECTED"}) == 1


async def test_refresh_requires_csrf_header_and_cookie(
    client: AsyncClient, make_user: UserFactory
) -> None:
    await make_user(email="csrf@example.com")
    await login(client, "csrf@example.com")

    no_header = await client.post("/api/v1/auth/refresh")
    assert no_header.status_code == 403
    assert no_header.json()["error"]["code"] == "CSRF_VALIDATION_FAILED"

    client.cookies.clear()
    no_cookie = await client.post("/api/v1/auth/refresh", headers=USER_PORTAL)
    assert no_cookie.status_code == 401


async def test_logout_revokes_refresh_token(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    await make_user(email="bye@example.com")
    signed_in = await login(client, "bye@example.com")
    cookie = signed_in.cookies[REFRESH_COOKIE]

    resp = await client.post("/api/v1/auth/logout", headers=USER_PORTAL)
    assert resp.status_code == 200
    assert await db.refresh_tokens.count_documents({"is_revoked": False}) == 0

    client.cookies.set(REFRESH_COOKIE, cookie, path="/api/v1/auth")
    refresh = await client.post("/api/v1/auth/refresh", headers=USER_PORTAL)
    assert refresh.status_code == 401
    # A logged-out token is merely invalid; it is not a stolen-token signal.
    assert await db.audit_logs.count_documents({"action": "REFRESH_TOKEN_REUSE_DETECTED"}) == 0


async def test_change_password_revokes_sessions(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    user = await make_user(email="change@example.com")
    await login(client, "change@example.com")

    wrong = await client.post(
        "/api/v1/auth/change-password",
        headers=bearer(user),
        json={"currentPassword": "nope", "newPassword": "N3w!Password"},
    )
    assert wrong.status_code == 401

    ok = await client.post(
        "/api/v1/auth/change-password",
        headers=bearer(user),
        json={"currentPassword": TEST_PASSWORD, "newPassword": "N3w!Password"},
    )
    assert ok.status_code == 200
    assert await db.refresh_tokens.count_documents({"is_revoked": False}) == 0
    assert (await login(client, "change@example.com", "N3w!Password")).status_code == 200
    assert (await login(client, "change@example.com")).status_code == 401


# --- Portal separation (admin app vs user app) ----------------------------------------------


async def test_login_requires_valid_client_portal_header(
    client: AsyncClient, make_user: UserFactory
) -> None:
    await make_user(email="portal@example.com")
    payload = {"email": "portal@example.com", "password": TEST_PASSWORD}

    missing = await client.post("/api/v1/auth/login", json=payload)
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "CSRF_VALIDATION_FAILED"

    bogus = await client.post(
        "/api/v1/auth/login", json=payload, headers={"X-SafeRoad-Client": "evil"}
    )
    assert bogus.status_code == 403


async def test_each_portal_admits_only_its_roles(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    admin = await make_user(role=UserRole.ADMIN, email="boss@example.com")
    await make_user(role=UserRole.USER, email="citizen@example.com")
    await make_user(role=UserRole.EMERGENCY_RESPONDER, email="medic2@example.com")

    for email, portal in (
        ("boss@example.com", "user"),
        ("citizen@example.com", "admin"),
        ("medic2@example.com", "admin"),
    ):
        resp = await login(client, email, portal=portal)
        assert resp.status_code == 403, (email, portal)
        assert resp.json()["error"]["code"] == "PORTAL_ACCESS_DENIED"
        assert "set-cookie" not in resp.headers

    admin_login = await login(client, "boss@example.com", portal="admin")
    assert admin_login.status_code == 200
    assert "saferoad_refresh_admin=" in admin_login.headers["set-cookie"]
    assert (await login(client, "citizen@example.com", portal="user")).status_code == 200
    assert await db.audit_logs.count_documents({"metadata.reason": "portal_mismatch"}) == 3
    assert admin.role == UserRole.ADMIN


async def test_portal_sessions_are_independent(client: AsyncClient, make_user: UserFactory) -> None:
    """An admin-app cookie cannot be used by the user app (and vice versa)."""
    await make_user(role=UserRole.ADMIN, email="root2@example.com")
    signed_in = await login(client, "root2@example.com", portal="admin")
    assert signed_in.status_code == 200

    from_user_app = await client.post("/api/v1/auth/refresh", headers=USER_PORTAL)
    assert from_user_app.status_code == 401  # no user-portal cookie

    from_admin_app = await client.post(
        "/api/v1/auth/refresh", headers={"X-SafeRoad-Client": "admin"}
    )
    assert from_admin_app.status_code == 200
