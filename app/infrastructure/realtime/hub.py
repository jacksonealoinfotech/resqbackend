"""Fan-out of change events to connected admin and user WebSocket clients.

Delivery:
  - REDIS_ENABLED=false: events go straight to the sockets connected to *this* process. Correct for
    one uvicorn process (`make dev`).
  - REDIS_ENABLED=true: events are published to a Redis channel; every process subscribes and
    delivers to its own sockets, so all admins get every event however many workers run.

Publishing never raises: a notification failure must not fail the API call that changed data.
Each client has a bounded queue; a client too slow to drain it is disconnected (it reconnects and
refetches), so one stuck browser can never grow server memory.
"""

import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from typing import Any

from bson import ObjectId
from starlette.websockets import WebSocket, WebSocketState

from app.common.utils import utc_now
from app.core.logging import get_logger
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.redis.client import get_redis_client

logger = get_logger("realtime")

REDIS_CHANNEL = "saferoad:realtime"
CLIENT_QUEUE_SIZE = 256
CLOSE_SLOW_CONSUMER = 4008
CLOSE_ACCESS_REVOKED = 4403


def _jsonable(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def build_message(
    event: RealtimeEvent,
    entity_id: Any,
    data: dict[str, Any],
    *,
    admins: bool = True,
    users: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        # Routing only: removed before the message is sent to a client.
        "audience": {"admins": admins, "users": [str(u) for u in users or []]},
        "type": "event",
        "event": event.value,
        "resource": event.resource.value,
        "action": event.action,
        "id": _jsonable(entity_id),
        "data": _jsonable(data),
        "at": utc_now().isoformat(),
    }


@dataclass(eq=False)
class RealtimeClient:
    websocket: WebSocket
    user_id: str
    is_admin: bool
    queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=CLIENT_QUEUE_SIZE)
    )
    close_code: int | None = None

    def offer(self, message: dict[str, Any]) -> None:
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            self.close_later(CLOSE_SLOW_CONSUMER)

    def close_later(self, code: int) -> None:
        """Ask the sender loop to close the socket (it owns all writes)."""
        if self.close_code is None:
            self.close_code = code
            with contextlib.suppress(asyncio.QueueFull):
                self.queue.put_nowait({"type": "close"})

    async def send_loop(self) -> None:
        while True:
            message = await self.queue.get()
            if message.get("type") == "close" or self.close_code is not None:
                if self.websocket.application_state != WebSocketState.DISCONNECTED:
                    await self.websocket.close(code=self.close_code or 1000)
                return
            await self.websocket.send_json(message)


class RealtimeHub:
    def __init__(self) -> None:
        self._clients: set[RealtimeClient] = set()
        self._listener: asyncio.Task[None] | None = None

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def register(self, client: RealtimeClient) -> None:
        self._clients.add(client)
        logger.info("realtime_client_connected", user_id=client.user_id, clients=len(self._clients))

    def unregister(self, client: RealtimeClient) -> None:
        self._clients.discard(client)
        logger.info(
            "realtime_client_disconnected", user_id=client.user_id, clients=len(self._clients)
        )

    def deliver(self, message: dict[str, Any]) -> None:
        """Hand a message to the matching sockets connected to this process."""
        audience = message.get("audience") or {"admins": True, "users": []}
        outgoing = {k: v for k, v in message.items() if k != "audience"}
        to_admins = bool(audience.get("admins"))
        to_users = set(audience.get("users") or [])
        revoked_user = (
            message.get("id") if message.get("event") == RealtimeEvent.USER_BLOCKED else None
        )
        for client in list(self._clients):
            if revoked_user is not None and client.user_id == revoked_user:
                client.close_later(CLOSE_ACCESS_REVOKED)  # a blocked account loses the feed
                continue
            if (client.is_admin and to_admins) or client.user_id in to_users:
                client.offer(outgoing)

    async def publish(
        self,
        event: RealtimeEvent,
        entity_id: Any,
        data: dict[str, Any] | None = None,
        *,
        admins: bool = True,
        users: list[Any] | None = None,
    ) -> None:
        try:
            message = build_message(event, entity_id, data or {}, admins=admins, users=users)
            redis = get_redis_client()
            if redis is None:
                self.deliver(message)
            else:
                await redis.publish(REDIS_CHANNEL, json.dumps(message))
        except Exception as err:
            logger.warning(
                "realtime_publish_failed", event_name=event.value, error=type(err).__name__
            )

    # ------------------------------------------------------------------ Redis fan-in

    async def start(self) -> None:
        if get_redis_client() is not None and self._listener is None:
            self._listener = asyncio.create_task(self._listen(), name="realtime-redis-listener")

    async def stop(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener
            self._listener = None
        for client in list(self._clients):
            client.close_later(1001)  # going away

    async def _listen(self) -> None:
        delay = 1.0
        while True:
            redis = get_redis_client()
            if redis is None:
                return
            try:
                async with redis.pubsub() as pubsub:
                    await pubsub.subscribe(REDIS_CHANNEL)
                    logger.info("realtime_redis_subscribed", channel=REDIS_CHANNEL)
                    delay = 1.0
                    async for item in pubsub.listen():
                        if item.get("type") == "message":
                            self.deliver(json.loads(item["data"]))
            except asyncio.CancelledError:
                raise
            except Exception as err:
                logger.warning(
                    "realtime_redis_listener_error", error=type(err).__name__, retry_in=delay
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)


hub = RealtimeHub()


async def publish_event(
    event: RealtimeEvent,
    entity_id: Any,
    data: dict[str, Any] | None = None,
    *,
    admins: bool = True,
    users: list[Any] | None = None,
) -> None:
    """Notify connected clients that something changed. Never raises.

    Admins receive every event unless `admins=False`; `users` lists account ids that should also
    receive it on their user socket (e.g. the owner of a video or camera).
    """
    await hub.publish(event, entity_id, data, admins=admins, users=users)
