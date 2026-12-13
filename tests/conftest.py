"""Pytest fixtures backed by a real MongoDB server.

Each test gets its own uniquely-named database (indexes created exactly as in production) which
is dropped afterwards. Point MONGODB_TEST_URI at a local server or a dedicated Atlas test
cluster; never at the production database.

Unit tests that do not request the `db` fixture run without MongoDB.
"""

import os
import re
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.core.config import get_settings
from app.core.security import create_access_token, hash_password
from app.db.indexes import ensure_indexes
from app.db.mongo import create_client, get_db
from app.main import create_app
from app.modules.auth.dependencies import (
    require_admin,
    require_approved_responder,
    require_user,
)
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository

MONGODB_TEST_URI = os.environ.get("MONGODB_TEST_URI", "mongodb://localhost:27017")
TEST_PASSWORD = "Str0ng!Passw0rd"
USER_PORTAL = {"X-SafeRoad-Client": "user"}
ADMIN_PORTAL = {"X-SafeRoad-Client": "admin"}


@pytest.fixture(autouse=True)
def reset_in_memory_state() -> None:
    from app.core.idempotency import _in_memory_idempotency_store
    from app.core.rate_limit import _in_memory_limiter

    _in_memory_limiter._requests.clear()
    _in_memory_idempotency_store._records.clear()


def _redact(uri: str) -> str:
    """Hide credentials so a failing test never prints the database password."""
    return re.sub(r"//[^@/]+@", "//***@", uri)


@pytest.fixture
async def mongo_client() -> AsyncGenerator[AsyncMongoClient[MongoDocument], None]:
    client = create_client(MONGODB_TEST_URI)
    try:
        await client.admin.command("ping")
    except Exception as err:
        await client.close()
        pytest.fail(
            f"MongoDB is required for this test but is unreachable at {_redact(MONGODB_TEST_URI)!r} "
            f"({type(err).__name__}). Start MongoDB or set MONGODB_TEST_URI.",
            pytrace=False,
        )
    yield client
    await client.close()


@pytest.fixture
async def db(
    mongo_client: AsyncMongoClient[MongoDocument],
) -> AsyncGenerator[AsyncDatabase[MongoDocument], None]:
    name = f"saferoad_test_{uuid.uuid4().hex[:12]}"
    database = mongo_client[name]
    await ensure_indexes(database)
    yield database
    await mongo_client.drop_database(name)


def _test_role_router() -> APIRouter:
    """Probe routes exercising the role guards (no real responder/user features exist yet)."""
    router = APIRouter(prefix="/__test__")

    @router.get("/admin-only")
    async def admin_only(user: UserDocument = Depends(require_admin)) -> dict[str, str]:
        return {"role": user.role.value}

    @router.get("/user-only")
    async def user_only(user: UserDocument = Depends(require_user)) -> dict[str, str]:
        return {"role": user.role.value}

    @router.get("/responder-only")
    async def responder_only(
        user: UserDocument = Depends(require_approved_responder),
    ) -> dict[str, str]:
        return {"role": user.role.value}

    return router


@pytest.fixture
def app_instance(db: AsyncDatabase[MongoDocument]) -> FastAPI:
    app = create_app()

    async def override_get_db() -> AsyncDatabase[MongoDocument]:
        return db

    app.dependency_overrides[get_db] = override_get_db
    app.include_router(_test_role_router(), prefix=get_settings().API_V1_PREFIX)
    return app


@pytest.fixture
async def client(app_instance: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=app_instance)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


UserFactory = Callable[..., Awaitable[UserDocument]]


@pytest.fixture
def make_user(db: AsyncDatabase[MongoDocument]) -> UserFactory:
    """Insert a user directly (bypassing the API) with any role/status combination."""

    async def _make(
        *,
        role: UserRole = UserRole.USER,
        email: str | None = None,
        account_status: AccountStatus = AccountStatus.ACTIVE,
        approval_status: ApprovalStatus | None = None,
        password: str = TEST_PASSWORD,
        **extra: Any,
    ) -> UserDocument:
        if approval_status is None:
            approval_status = (
                ApprovalStatus.PENDING
                if role == UserRole.EMERGENCY_RESPONDER
                else ApprovalStatus.NOT_REQUIRED
            )
        user = UserDocument(
            full_name=f"{role.value.title()} Tester",
            email=email or f"{role.value.lower()}_{uuid.uuid4().hex[:8]}@example.com",
            phone="+15551234567",
            password_hash=hash_password(password),
            role=role,
            account_status=account_status,
            approval_status=approval_status,
            **extra,
        )
        return await UserRepository(db).create(user)

    return _make


def bearer(user: UserDocument, **claims: Any) -> dict[str, str]:
    token = create_access_token(
        subject=user.id_str, roles=[user.role.value], extra_claims=claims or None
    )
    return {"Authorization": f"Bearer {token}"}


async def login(
    client: AsyncClient, email: str, password: str = TEST_PASSWORD, *, portal: str = "user"
) -> Any:
    """Sign in through the given web app ("user" or "admin")."""
    return await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers={"X-SafeRoad-Client": portal},
    )


def registration_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "fullName": "Asha Kumar",
        "email": f"asha_{uuid.uuid4().hex[:8]}@example.com",
        "phone": "+91 98765 43210",
        "password": TEST_PASSWORD,
        "confirmPassword": TEST_PASSWORD,
    }
    payload.update(overrides)
    return payload


def responder_payload(**overrides: Any) -> dict[str, Any]:
    payload = registration_payload(
        organizationName="City General Hospital",
        designation="Paramedic",
        address="12 Ring Road",
    )
    payload.update(overrides)
    return payload
