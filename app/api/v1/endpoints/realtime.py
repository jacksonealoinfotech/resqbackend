"""Real-time feeds: `WS /api/v1/ws/admin` (every change) and `WS /api/v1/ws/user` (events about
the caller's own videos, detections, cameras, incidents and notifications).

Protocol (JSON text frames):
  1. Connect, then send within 10 s:   {"type": "auth", "token": "<access token>"}
     The token is sent in a message, not the URL, so it never lands in proxy/access logs.
  2. Server replies:                   {"type": "ready", "user": {...}, "events": [...]}
  3. Server pushes change events:      {"type": "event", "event": "detection.completed",
                                         "resource": "detections", "action": "completed",
                                         "id": "...", "data": {...}, "at": "..."}
  4. Server sends {"type": "ping"} every 25 s; the client may send {"type": "ping"} and gets
     {"type": "pong"}.

Close codes: 4400 bad message, 4401 not authenticated, 4403 not allowed on this feed (also sent
when the account is blocked while connected), 4408 no auth message in time, 4008 client too slow,
1008 origin not allowed.
"""

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.common.validators import parse_object_id
from app.core.config import get_settings
from app.core.exceptions import AuthenticationError
from app.core.logging import get_logger
from app.core.security import decode_access_token
from app.db.mongo import get_db
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import RealtimeClient, hub
from app.modules.auth.policies import evaluate_account_status
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository

logger = get_logger("realtime_ws")
router = APIRouter(tags=["Realtime"])

AUTH_TIMEOUT_SECONDS = 10.0
HEARTBEAT_SECONDS = 25.0
CLOSE_BAD_MESSAGE = 4400
CLOSE_UNAUTHENTICATED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_AUTH_TIMEOUT = 4408


def _origin_allowed(websocket: WebSocket) -> bool:
    """Browsers always send Origin; reject pages not on the CORS allow-list (CSWSH defence)."""
    origin = websocket.headers.get("origin")
    if origin is None:
        return True  # non-browser client (scripts, tests); still needs a valid admin token
    allowed = get_settings().ALLOWED_CORS_ORIGINS
    return origin in (allowed if isinstance(allowed, list) else [allowed])


type Gate = Callable[[UserDocument | None], bool]


def _is_active_admin(user: UserDocument | None) -> bool:
    return (
        user is not None and user.role == UserRole.ADMIN and evaluate_account_status(user).granted
    )


def _is_active_member(user: UserDocument | None) -> bool:
    """Users and responders (admins use the admin feed)."""
    return (
        user is not None and user.role != UserRole.ADMIN and evaluate_account_status(user).granted
    )


async def _authenticate(
    websocket: WebSocket, users: UserRepository, allowed: Gate
) -> tuple[UserDocument | None, int]:
    """Read the auth message. Returns (user, 0) or (None, close_code)."""
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT_SECONDS)
    except TimeoutError:
        return None, CLOSE_AUTH_TIMEOUT
    try:
        message: Any = json.loads(raw)
    except ValueError:
        return None, CLOSE_BAD_MESSAGE
    if not isinstance(message, dict):
        return None, CLOSE_BAD_MESSAGE
    token = message.get("token")
    if message.get("type") != "auth" or not isinstance(token, str) or not token:
        return None, CLOSE_UNAUTHENTICATED
    try:
        payload = decode_access_token(token)
    except AuthenticationError:
        return None, CLOSE_UNAUTHENTICATED
    user_id = parse_object_id(str(payload.get("sub", "")))
    user = await users.get_by_id(user_id) if user_id else None
    if user is None:
        return None, CLOSE_UNAUTHENTICATED
    if not allowed(user):
        return None, CLOSE_FORBIDDEN
    return user, 0


async def _receive_loop(websocket: WebSocket, client: RealtimeClient) -> None:
    while True:
        raw = await websocket.receive_text()
        with contextlib.suppress(ValueError):
            message = json.loads(raw)
            if isinstance(message, dict) and message.get("type") == "ping":
                client.offer({"type": "pong"})


async def _heartbeat(
    client: RealtimeClient, users: UserRepository, user: UserDocument, allowed: Gate
) -> None:
    """Keep proxies from idling the socket out and re-check the account is still allowed."""
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        if not allowed(await users.get_by_id(user.id)):
            client.close_later(CLOSE_FORBIDDEN)
            return
        client.offer({"type": "ping"})


@router.websocket("/ws/admin")
async def admin_realtime(
    websocket: WebSocket, db: AsyncDatabase[MongoDocument] = Depends(get_db)
) -> None:
    await _serve(websocket, UserRepository(db), _is_active_admin, is_admin=True)


@router.websocket("/ws/user")
async def user_realtime(
    websocket: WebSocket, db: AsyncDatabase[MongoDocument] = Depends(get_db)
) -> None:
    await _serve(websocket, UserRepository(db), _is_active_member, is_admin=False)


async def _serve(
    websocket: WebSocket, users: UserRepository, allowed: Gate, *, is_admin: bool
) -> None:
    if not _origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        user, close_code = await _authenticate(websocket, users, allowed)
    except WebSocketDisconnect:
        return
    if user is None:
        await websocket.close(code=close_code)
        return

    client = RealtimeClient(websocket=websocket, user_id=user.id_str, is_admin=is_admin)
    await websocket.send_json(
        {
            "type": "ready",
            "user": {"id": user.id_str, "fullName": user.full_name},
            "events": [e.value for e in RealtimeEvent],
        }
    )
    hub.register(client)
    tasks = [
        asyncio.create_task(client.send_loop()),
        asyncio.create_task(_receive_loop(websocket, client)),
        asyncio.create_task(_heartbeat(client, users, user, allowed)),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if error is not None and not isinstance(error, WebSocketDisconnect):
                logger.warning("realtime_socket_error", error=type(error).__name__)
    finally:
        hub.unregister(client)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
