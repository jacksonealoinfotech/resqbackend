"""Responder application lifecycle and admin approval endpoints (real MongoDB)."""

from bson import ObjectId
from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import ApprovalStatus, UserRole
from app.common.types import MongoDocument
from tests.conftest import UserFactory, bearer, login, responder_payload

ADMIN_BASE = "/api/v1/admin/responders"


async def test_responder_registration_creates_pending_account(
    client: AsyncClient, db: AsyncDatabase[MongoDocument]
) -> None:
    payload = responder_payload(email="medic@example.com")
    resp = await client.post("/api/v1/auth/responder/register", json=payload)

    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["role"] == "EMERGENCY_RESPONDER"
    assert data["approvalStatus"] == "PENDING"
    assert data["organizationName"] == "City General Hospital"
    assert "approve" in resp.json()["message"].lower()

    stored = await db.users.find_one({"email": "medic@example.com"})
    assert stored is not None and stored["approval_status"] == "PENDING"


async def test_responder_registration_requires_org_and_rejects_self_approval(
    client: AsyncClient, db: AsyncDatabase[MongoDocument]
) -> None:
    missing_org = responder_payload()
    del missing_org["organizationName"]
    assert (
        await client.post("/api/v1/auth/responder/register", json=missing_org)
    ).status_code == 422

    self_approved = responder_payload(approvalStatus="APPROVED")
    assert (
        await client.post("/api/v1/auth/responder/register", json=self_approved)
    ).status_code == 422

    as_admin = responder_payload(role="ADMIN")
    assert (await client.post("/api/v1/auth/responder/register", json=as_admin)).status_code == 422
    assert await db.users.count_documents({}) == 0


async def test_pending_responder_can_sign_in_but_not_use_responder_features(
    client: AsyncClient, make_user: UserFactory
) -> None:
    responder = await make_user(role=UserRole.EMERGENCY_RESPONDER, email="pending@example.com")

    signed_in = await login(client, "pending@example.com")
    assert signed_in.status_code == 200
    user = signed_in.json()["data"]["user"]
    assert user["approvalStatus"] == "PENDING"
    assert user["accessGranted"] is False
    assert user["permissions"] == ["application:view"]

    me = await client.get("/api/v1/auth/me", headers=bearer(responder))
    assert me.status_code == 200

    feature = await client.get("/api/v1/__test__/responder-only", headers=bearer(responder))
    assert feature.status_code == 403
    assert feature.json()["error"]["code"] == "APPROVAL_PENDING"

    admin_area = await client.get(ADMIN_BASE, headers=bearer(responder))
    assert admin_area.status_code == 403


async def test_admin_endpoints_reject_non_admins(
    client: AsyncClient, make_user: UserFactory
) -> None:
    user = await make_user(role=UserRole.USER)
    approved = await make_user(
        role=UserRole.EMERGENCY_RESPONDER, approval_status=ApprovalStatus.APPROVED
    )
    target = await make_user(role=UserRole.EMERGENCY_RESPONDER)

    for principal in (user, approved):
        headers = bearer(principal)
        assert (await client.get(f"{ADMIN_BASE}/pending", headers=headers)).status_code == 403
        assert (await client.get(ADMIN_BASE, headers=headers)).status_code == 403
        assert (
            await client.get(f"{ADMIN_BASE}/{target.id_str}", headers=headers)
        ).status_code == 403
        assert (
            await client.patch(f"{ADMIN_BASE}/{target.id_str}/approve", headers=headers)
        ).status_code == 403
        assert (
            await client.patch(
                f"{ADMIN_BASE}/{target.id_str}/reject", headers=headers, json={"reason": "no"}
            )
        ).status_code == 403

    assert (await client.get(ADMIN_BASE)).status_code == 401


async def test_admin_lists_and_views_applications(
    client: AsyncClient, make_user: UserFactory
) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    pending = await make_user(
        role=UserRole.EMERGENCY_RESPONDER, organization_name="Metro Ambulance Service"
    )
    await make_user(role=UserRole.EMERGENCY_RESPONDER, approval_status=ApprovalStatus.APPROVED)
    await make_user(role=UserRole.USER)

    queue = await client.get(f"{ADMIN_BASE}/pending", headers=bearer(admin))
    assert queue.status_code == 200
    page = queue.json()["data"]
    assert [item["id"] for item in page["items"]] == [pending.id_str]
    assert page["pagination"]["totalItems"] == 1

    everyone = await client.get(ADMIN_BASE, headers=bearer(admin), params={"pageSize": 1})
    assert everyone.json()["data"]["pagination"]["totalItems"] == 2
    assert len(everyone.json()["data"]["items"]) == 1

    approved_only = await client.get(
        ADMIN_BASE, headers=bearer(admin), params={"status": "APPROVED"}
    )
    assert approved_only.json()["data"]["pagination"]["totalItems"] == 1

    searched = await client.get(ADMIN_BASE, headers=bearer(admin), params={"search": "metro amb"})
    assert [i["id"] for i in searched.json()["data"]["items"]] == [pending.id_str]

    # Regex metacharacters in search are treated literally.
    literal = await client.get(ADMIN_BASE, headers=bearer(admin), params={"search": ".*"})
    assert literal.json()["data"]["pagination"]["totalItems"] == 0

    detail = await client.get(f"{ADMIN_BASE}/{pending.id_str}", headers=bearer(admin))
    assert detail.status_code == 200
    assert detail.json()["data"]["organizationName"] == "Metro Ambulance Service"
    assert "passwordHash" not in detail.json()["data"]


async def test_unknown_or_non_responder_ids_return_404(
    client: AsyncClient, make_user: UserFactory
) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    ordinary = await make_user(role=UserRole.USER)
    for responder_id in ("not-an-id", str(ObjectId()), ordinary.id_str):
        resp = await client.get(f"{ADMIN_BASE}/{responder_id}", headers=bearer(admin))
        assert resp.status_code == 404
        approve = await client.patch(f"{ADMIN_BASE}/{responder_id}/approve", headers=bearer(admin))
        assert approve.status_code == 404


async def test_approval_grants_access_and_cannot_be_repeated(
    client: AsyncClient, make_user: UserFactory, db: AsyncDatabase[MongoDocument]
) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    responder = await make_user(role=UserRole.EMERGENCY_RESPONDER, email="approve@example.com")

    resp = await client.patch(
        f"{ADMIN_BASE}/{responder.id_str}/approve",
        headers=bearer(admin),
        json={"note": "Verified hospital ID"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["approvalStatus"] == "APPROVED"
    assert data["approvedBy"] == admin.id_str
    assert data["approvedAt"] is not None

    signed_in = await login(client, "approve@example.com")
    assert signed_in.json()["data"]["user"]["accessGranted"] is True
    feature = await client.get("/api/v1/__test__/responder-only", headers=bearer(responder))
    assert feature.status_code == 200

    again = await client.patch(f"{ADMIN_BASE}/{responder.id_str}/approve", headers=bearer(admin))
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    flip = await client.patch(
        f"{ADMIN_BASE}/{responder.id_str}/reject", headers=bearer(admin), json={"reason": "oops"}
    )
    assert flip.status_code == 409

    stored = await db.users.find_one({"_id": responder.id})
    assert stored is not None and stored["approval_status"] == "APPROVED"


async def test_rejection_blocks_access_and_is_final(
    client: AsyncClient, make_user: UserFactory
) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    responder = await make_user(role=UserRole.EMERGENCY_RESPONDER, email="reject@example.com")

    no_reason = await client.patch(
        f"{ADMIN_BASE}/{responder.id_str}/reject", headers=bearer(admin), json={}
    )
    assert no_reason.status_code == 422

    resp = await client.patch(
        f"{ADMIN_BASE}/{responder.id_str}/reject",
        headers=bearer(admin),
        json={"reason": "Could not verify credentials"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["approvalStatus"] == "REJECTED"
    assert data["rejectedBy"] == admin.id_str
    assert data["rejectionReason"] == "Could not verify credentials"

    signed_in = await login(client, "reject@example.com")
    assert signed_in.status_code == 200
    assert signed_in.json()["data"]["user"]["accessGranted"] is False

    feature = await client.get("/api/v1/__test__/responder-only", headers=bearer(responder))
    assert feature.status_code == 403
    assert feature.json()["error"]["code"] == "APPROVAL_REJECTED"

    approve_after = await client.patch(
        f"{ADMIN_BASE}/{responder.id_str}/approve", headers=bearer(admin)
    )
    assert approve_after.status_code == 409
