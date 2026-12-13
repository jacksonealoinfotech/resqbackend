"""Self-service profile endpoints (real MongoDB)."""

from httpx import AsyncClient

from app.common.enums import UserRole
from tests.conftest import UserFactory, bearer


async def test_get_and_update_my_profile(client: AsyncClient, make_user: UserFactory) -> None:
    user = await make_user(role=UserRole.USER)

    me = await client.get("/api/v1/users/me", headers=bearer(user))
    assert me.status_code == 200
    assert me.json()["data"]["id"] == user.id_str

    updated = await client.patch(
        "/api/v1/users/me",
        headers=bearer(user),
        json={"fullName": "Renamed Person", "phone": "+44 20 7946 0958"},
    )
    assert updated.status_code == 200
    data = updated.json()["data"]
    assert data["fullName"] == "Renamed Person"
    assert data["phone"] == "+442079460958"


async def test_profile_requires_authentication(client: AsyncClient) -> None:
    assert (await client.get("/api/v1/users/me")).status_code == 401
    assert (await client.patch("/api/v1/users/me", json={"fullName": "X Y"})).status_code == 401
