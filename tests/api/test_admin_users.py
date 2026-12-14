"""Administrator user management (real MongoDB)."""

from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, UserRole
from app.common.types import MongoDocument
from tests.conftest import TEST_PASSWORD, UserFactory, bearer, login

BASE = "/api/v1/admin/users"
NEW_PASSWORD = "N3w!Passw0rd"


async def test_only_admins_can_manage_users(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user()
    assert (await client.get(BASE, headers=bearer(user))).status_code == 403
    assert (await client.get(BASE)).status_code == 401
    assert (
        await client.patch(f"{BASE}/{user.id_str}/block", json={"reason": "x" * 5})
    ).status_code == 401


async def test_list_filter_search_and_stats(client: AsyncClient, make_user: UserFactory) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    asha = await make_user(email="asha.kumar@example.com")
    await make_user(role=UserRole.EMERGENCY_RESPONDER)
    await make_user(account_status=AccountStatus.SUSPENDED)

    everyone = (await client.get(BASE, headers=bearer(admin))).json()["data"]
    assert everyone["pagination"]["totalItems"] == 4
    assert all("passwordHash" not in u for u in everyone["items"])

    found = (await client.get(f"{BASE}?search=ASHA.k", headers=bearer(admin))).json()["data"]
    assert [u["id"] for u in found["items"]] == [asha.id_str]

    responders = await client.get(f"{BASE}?role=EMERGENCY_RESPONDER", headers=bearer(admin))
    assert responders.json()["data"]["items"][0]["role"] == "EMERGENCY_RESPONDER"
    blocked = await client.get(f"{BASE}?status=SUSPENDED", headers=bearer(admin))
    assert blocked.json()["data"]["pagination"]["totalItems"] == 1

    stats = (await client.get(f"{BASE}/stats", headers=bearer(admin))).json()["data"]
    assert stats == {
        "total": 4,
        "admins": 1,
        "users": 2,
        "responders": 1,
        "active": 3,
        "inactive": 0,
        "blocked": 1,
        "pendingResponders": 1,
        "newLast7Days": 4,
    }


async def test_detail_includes_activity(client: AsyncClient, make_user: UserFactory) -> None:
    admin, user = await make_user(role=UserRole.ADMIN), await make_user()
    res = await client.get(f"{BASE}/{user.id_str}", headers=bearer(admin))
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["email"] == user.email
    assert data["activity"] == {
        "videosUploaded": 0,
        "detectionChecks": 0,
        "completedChecks": 0,
        "failedChecks": 0,
        "accidentsDetected": 0,
        "lastCheckAt": None,
    }
    assert (
        await client.get(f"{BASE}/000000000000000000000000", headers=bearer(admin))
    ).status_code == 404


async def test_edit_user(client: AsyncClient, make_user: UserFactory) -> None:
    admin, user = await make_user(role=UserRole.ADMIN), await make_user()
    other = await make_user()

    res = await client.patch(
        f"{BASE}/{user.id_str}",
        headers=bearer(admin),
        json={
            "fullName": "Edited Name",
            "phone": "+91 98765 43210",
            "email": "New.Address@Example.com",
        },
    )
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["fullName"], data["phone"], data["email"]) == (
        "Edited Name",
        "+919876543210",
        "new.address@example.com",
    )

    duplicate = await client.patch(
        f"{BASE}/{user.id_str}", headers=bearer(admin), json={"email": other.email}
    )
    assert duplicate.status_code == 409
    responder_only = await client.patch(
        f"{BASE}/{user.id_str}", headers=bearer(admin), json={"designation": "Paramedic"}
    )
    assert responder_only.status_code == 400
    smuggled = await client.patch(
        f"{BASE}/{user.id_str}", headers=bearer(admin), json={"role": "ADMIN"}
    )
    assert smuggled.status_code == 422


async def test_block_and_unblock(
    client: AsyncClient, db: AsyncDatabase[MongoDocument], make_user: UserFactory
) -> None:
    admin, user = await make_user(role=UserRole.ADMIN), await make_user()
    assert (await login(client, user.email)).status_code == 200  # creates a refresh session

    blocked = await client.patch(
        f"{BASE}/{user.id_str}/block", headers=bearer(admin), json={"reason": "Spam uploads"}
    )
    assert blocked.status_code == 200
    data = blocked.json()["data"]
    assert data["accountStatus"] == "SUSPENDED"
    assert data["blockReason"] == "Spam uploads" and data["blockedBy"] == admin.id_str

    # Access stops at once: existing token, new sign-in and refresh sessions all fail.
    assert (await client.get("/api/v1/users/me", headers=bearer(user))).status_code == 403
    assert (await login(client, user.email)).status_code in (401, 403)
    assert (
        await db["refresh_tokens"].count_documents({"user_id": user.id, "is_revoked": False}) == 0
    )

    again = await client.patch(
        f"{BASE}/{user.id_str}/block", headers=bearer(admin), json={"reason": "twice"}
    )
    assert again.status_code == 409

    unblocked = await client.patch(f"{BASE}/{user.id_str}/unblock", headers=bearer(admin))
    assert unblocked.status_code == 200
    assert unblocked.json()["data"]["accountStatus"] == "ACTIVE"
    assert unblocked.json()["data"]["blockReason"] == "Spam uploads"  # kept as history
    assert (await login(client, user.email)).status_code == 200
    assert (
        await client.patch(f"{BASE}/{user.id_str}/unblock", headers=bearer(admin))
    ).status_code == 409

    audit = await db["audit_logs"].count_documents(
        {"action": "ACCOUNT_STATUS_CHANGED", "target_id": user.id_str}
    )
    assert audit == 2


async def test_block_safeguards(client: AsyncClient, make_user: UserFactory) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    own = await client.patch(
        f"{BASE}/{admin.id_str}/block", headers=bearer(admin), json={"reason": "oops"}
    )
    assert own.status_code == 403

    # Another administrator can be blocked (the acting admin always remains active).
    second = await make_user(role=UserRole.ADMIN)
    assert (
        await client.patch(
            f"{BASE}/{second.id_str}/block", headers=bearer(admin), json={"reason": "left"}
        )
    ).status_code == 200


async def test_admin_password_reset(
    client: AsyncClient, db: AsyncDatabase[MongoDocument], make_user: UserFactory
) -> None:
    admin, user = await make_user(role=UserRole.ADMIN), await make_user()
    assert (await login(client, user.email)).status_code == 200

    weak = await client.patch(
        f"{BASE}/{user.id_str}/password", headers=bearer(admin), json={"newPassword": "short"}
    )
    assert weak.status_code == 422

    res = await client.patch(
        f"{BASE}/{user.id_str}/password", headers=bearer(admin), json={"newPassword": NEW_PASSWORD}
    )
    assert res.status_code == 200
    assert (
        await db["refresh_tokens"].count_documents({"user_id": user.id, "is_revoked": False}) == 0
    )
    assert (await login(client, user.email, TEST_PASSWORD)).status_code == 401
    assert (await login(client, user.email, NEW_PASSWORD)).status_code == 200
