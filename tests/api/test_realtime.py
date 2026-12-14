"""Admin real-time WebSocket feed (real MongoDB, driven over raw ASGI on the test's event loop)."""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.core.security import create_access_token
from app.infrastructure.realtime.hub import hub
from app.modules.users.models import UserDocument
from tests.api.test_detection import BrightFrameStub, _make_video, stub_model, uploads  # noqa: F401
from tests.conftest import UserFactory, bearer

WS_PATH = "/api/v1/ws/admin"
RECEIVE_TIMEOUT = 5.0


class WebSocketDriver:
    """Minimal ASGI WebSocket client running the app in the current event loop."""

    def __init__(
        self, app: FastAPI, headers: list[tuple[str, str]] | None = None, path: str = WS_PATH
    ) -> None:
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or [])],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            "subprotocols": [],
        }
        self._to_app.put_nowait({"type": "websocket.connect"})
        self.task = asyncio.create_task(app(scope, self._to_app.get, self._from_app.put))

    async def send(self, payload: Any) -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        await self._to_app.put({"type": "websocket.receive", "text": text})

    async def receive(self) -> dict[str, Any]:
        return await asyncio.wait_for(self._from_app.get(), RECEIVE_TIMEOUT)

    async def receive_json(self) -> dict[str, Any]:
        message = await self.receive()
        while message["type"] == "websocket.accept":
            message = await self.receive()
        assert message["type"] == "websocket.send", message
        data: dict[str, Any] = json.loads(message["text"])
        return data

    async def closed_with(self) -> int:
        message = await self.receive()
        while message["type"] in ("websocket.accept", "websocket.send"):
            message = await self.receive()
        assert message["type"] == "websocket.close", message
        return int(message.get("code", 1000))

    async def next_event(self, name: str) -> dict[str, Any]:
        while True:
            message = await self.receive_json()
            if message.get("type") == "event" and message["event"] == name:
                return message

    async def disconnect(self) -> None:
        await self._to_app.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


@pytest.fixture
async def connect(
    app_instance: FastAPI,
) -> AsyncGenerator[Callable[..., WebSocketDriver], None]:
    drivers: list[WebSocketDriver] = []

    def _open(headers: list[tuple[str, str]] | None = None, path: str = WS_PATH) -> WebSocketDriver:
        driver = WebSocketDriver(app_instance, headers, path)
        drivers.append(driver)
        return driver

    yield _open
    for driver in drivers:
        if not driver.task.done():
            await driver.disconnect()
    assert hub.client_count == 0


def _token(user: UserDocument) -> str:
    return create_access_token(subject=user.id_str, roles=[user.role.value])


async def _ready_admin(
    connect: Callable[..., WebSocketDriver], admin: UserDocument
) -> WebSocketDriver:
    ws = connect()
    await ws.send({"type": "auth", "token": _token(admin)})
    ready = await ws.receive_json()
    assert ready["type"] == "ready" and ready["user"]["id"] == admin.id_str
    assert "detection.completed" in ready["events"]
    return ws


async def test_rejects_unauthenticated_and_non_admin(
    connect: Callable[..., WebSocketDriver], make_user: UserFactory
) -> None:
    ws = connect()
    await ws.send({"type": "auth", "token": "not-a-jwt"})
    assert await ws.closed_with() == 4401

    ws = connect()
    await ws.send("{broken json")
    assert await ws.closed_with() == 4400

    ws = connect()
    await ws.send({"type": "hello"})
    assert await ws.closed_with() == 4401

    user = await make_user()
    ws = connect()
    await ws.send({"type": "auth", "token": _token(user)})
    assert await ws.closed_with() == 4403


async def test_rejects_foreign_origin(connect: Callable[..., WebSocketDriver]) -> None:
    ws = connect(headers=[("Origin", "https://evil.example")])
    assert await ws.closed_with() == 1008


async def test_ping_pong(connect: Callable[..., WebSocketDriver], make_user: UserFactory) -> None:
    ws = await _ready_admin(connect, await make_user(role=UserRole.ADMIN))
    await ws.send({"type": "ping"})
    assert await ws.receive_json() == {"type": "pong"}


async def test_detection_lifecycle_events(
    connect: Callable[..., WebSocketDriver],
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,  # noqa: F811
    stub_model: BrightFrameStub,  # noqa: F811
) -> None:
    admin, user = await make_user(role=UserRole.ADMIN), await make_user()
    video = await _make_video(db, user, uploads, [20 <= i < 40 for i in range(60)])
    ws = await _ready_admin(connect, admin)

    await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(user))

    queued = await ws.next_event("detection.queued")
    assert queued["resource"] == "detections" and queued["action"] == "queued"
    assert queued["data"]["videoId"] == video.id_str
    assert queued["data"]["videoFilename"] == "clip.mp4"
    await ws.next_event("detection.processing")
    done = await ws.next_event("detection.completed")
    assert done["id"] == queued["id"]
    assert done["data"]["accidentDetected"] is True and done["data"]["status"] == "completed"


async def test_user_management_events_and_blocked_admin_is_disconnected(
    connect: Callable[..., WebSocketDriver], client: AsyncClient, make_user: UserFactory
) -> None:
    admin = await make_user(role=UserRole.ADMIN)
    other_admin = await make_user(role=UserRole.ADMIN)
    watcher = await _ready_admin(connect, admin)
    victim = await _ready_admin(connect, other_admin)

    registered = await client.post(
        "/api/v1/auth/register",
        json={
            "fullName": "New Person",
            "email": "new.person@example.com",
            "phone": "+15551230000",
            "password": "Str0ng!Passw0rd",
            "confirmPassword": "Str0ng!Passw0rd",
        },
    )
    assert registered.status_code == 201
    event = await watcher.next_event("user.registered")
    assert event["resource"] == "users" and event["data"]["role"] == "USER"

    blocked = await client.patch(
        f"/api/v1/admin/users/{other_admin.id_str}/block",
        headers=bearer(admin),
        json={"reason": "Left the team"},
    )
    assert blocked.status_code == 200
    event = await watcher.next_event("user.blocked")
    assert event["id"] == other_admin.id_str and event["data"]["reason"] == "Left the team"
    assert await victim.closed_with() == 4403  # the blocked admin loses the feed at once


async def test_user_feed_gets_own_changes_only(
    connect: Callable[..., WebSocketDriver],
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,  # noqa: F811
    stub_model: BrightFrameStub,  # noqa: F811
) -> None:
    admin, user, stranger = (
        await make_user(role=UserRole.ADMIN),
        await make_user(),
        await make_user(),
    )
    ws = connect(path="/api/v1/ws/user")
    await ws.send({"type": "auth", "token": _token(user)})
    assert (await ws.receive_json())["type"] == "ready"

    # Another user's activity must not reach this socket.
    other_video = await _make_video(db, stranger, uploads, [False] * 10)
    await client.post(f"/api/v1/videos/{other_video.id_str}/detect", headers=bearer(stranger))

    video = await _make_video(db, user, uploads, [20 <= i < 40 for i in range(60)])
    await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(user))
    # The stranger's events were published first; had any leaked, it would arrive before ours.
    queued = await ws.receive_json()
    assert queued["event"] == "detection.queued" and queued["data"]["videoId"] == video.id_str
    done = await ws.next_event("detection.completed")
    assert done["data"]["videoId"] == video.id_str

    res = await client.patch(
        "/api/v1/users/me", headers=bearer(user), json={"fullName": "New Name"}
    )
    assert res.status_code == 200
    event = await ws.next_event("user.updated")
    assert event["id"] == user.id_str and event["data"]["fields"] == ["full_name"]

    res = await client.patch(
        f"/api/v1/admin/users/{user.id_str}", headers=bearer(admin), json={"fullName": "By Admin"}
    )
    assert res.status_code == 200
    event = await ws.next_event("user.updated")
    assert event["id"] == user.id_str and event["data"]["changedBy"] == admin.id_str
