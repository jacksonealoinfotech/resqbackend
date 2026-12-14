"""Cameras, live monitoring, incidents and notifications (real MongoDB, real monitor thread)."""

import asyncio
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.core.config import get_settings
from app.infrastructure.realtime.hub import RealtimeClient, hub
from app.modules.cameras.monitor import AccidentWindow, MonitorSettings
from app.modules.cameras.streams import mask_stream_url
from app.modules.cameras.supervisor import CameraSupervisor
from app.modules.detection.model import Detection
from tests.api.test_detection import BrightFrameStub, stub_model  # noqa: F401
from tests.conftest import UserFactory, bearer

RTSP = "rtsp://admin:s3cret@192.168.1.20:554/stream1"


# ---------------------------------------------------------------------- pure logic


def _settings(**overrides: Any) -> MonitorSettings:
    values: dict[str, Any] = {
        "sample_fps": 2,
        "confidence_threshold": 0.5,
        "window_seconds": 3.0,
        "min_hits": 3,
        "cooldown_seconds": 60.0,
        "reconnect_max_seconds": 5,
    }
    values.update(overrides)
    return MonitorSettings(**values)


def _det(conf: float) -> list[Detection]:
    return [Detection("accident", conf, (0, 0, 1, 1))] if conf else []


def test_window_needs_enough_hits_inside_the_window() -> None:
    window = AccidentWindow(_settings())
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    assert window.observe(0.0, frame, _det(0.9)) is None
    assert window.observe(0.5, frame, _det(0.2)) is None  # below threshold
    assert window.observe(4.0, frame, _det(0.9)) is None  # first hit expired
    assert window.observe(4.5, frame, _det(0.95)) is None
    signal = window.observe(5.0, frame, _det(0.8))
    assert signal is not None and signal.frame_hits == 3 and signal.confidence == 0.95


def test_window_cooldown_suppresses_repeat_alerts() -> None:
    window = AccidentWindow(_settings(min_hits=1, cooldown_seconds=60))
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    assert window.observe(0.0, frame, _det(0.9)) is not None
    assert window.observe(30.0, frame, _det(0.9)) is None
    assert window.observe(61.0, frame, _det(0.9)) is not None
    # Cooldown also survives a monitor restart through `last_incident_age`.
    restarted = AccidentWindow(_settings(min_hits=1, cooldown_seconds=60), last_incident_age=10)
    assert restarted.observe(time.monotonic(), frame, _det(0.9)) is None


def test_stream_url_masking() -> None:
    assert mask_stream_url(RTSP) == "rtsp://admin:****@192.168.1.20:554/stream1"
    assert mask_stream_url("http://cam.local/video") == "http://cam.local/video"


# ---------------------------------------------------------------------- helpers


@pytest.fixture
def file_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "CAMERA_ALLOW_FILE_SOURCES", True)


def _write_clip(path: Path, bright: list[bool], fps: int = 20) -> str:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter.fourcc(*"mp4v"), fps, (64, 48))
    for is_bright in bright:
        writer.write(np.full((48, 64, 3), 255 if is_bright else 0, dtype=np.uint8))
    writer.release()
    return str(path)


class EventSink:
    """Captures what a connected socket client would receive."""

    def __init__(self, user_id: str, *, is_admin: bool) -> None:
        self.client = RealtimeClient(websocket=None, user_id=user_id, is_admin=is_admin)  # type: ignore[arg-type]
        hub.register(self.client)

    def events(self) -> list[dict[str, Any]]:
        out = []
        while not self.client.queue.empty():
            out.append(self.client.queue.get_nowait())
        return out

    def close(self) -> None:
        hub.unregister(self.client)


# ---------------------------------------------------------------------- camera API


async def test_link_list_update_and_ownership(client: AsyncClient, make_user: UserFactory) -> None:
    owner, other = await make_user(), await make_user()
    created = await client.post(
        "/api/v1/cameras",
        headers=bearer(owner),
        json={
            "name": "Anna Salai Junction",
            "streamUrl": RTSP,
            "latitude": 13.0604,
            "longitude": 80.2496,
            "locationName": "Anna Salai, Chennai",
            "monitoringEnabled": False,
        },
    )
    assert created.status_code == 201
    cam = created.json()["data"]
    assert cam["streamUrl"] == "rtsp://admin:****@192.168.1.20:554/stream1"  # never the password
    assert cam["status"] == "idle"
    assert cam["location"] == {
        "latitude": 13.0604,
        "longitude": 80.2496,
        "name": "Anna Salai, Chennai",
    }

    bad = await client.post(
        "/api/v1/cameras", headers=bearer(owner), json={"name": "x1", "streamUrl": "/etc/passwd"}
    )
    assert bad.status_code == 422  # file paths are refused unless explicitly enabled
    half = await client.post(
        "/api/v1/cameras",
        headers=bearer(owner),
        json={"name": "Cam", "streamUrl": RTSP, "latitude": 13.0},
    )
    assert half.status_code == 422

    listing = (await client.get("/api/v1/cameras", headers=bearer(owner))).json()["data"]
    assert [c["id"] for c in listing["items"]] == [cam["id"]]
    assert (await client.get("/api/v1/cameras", headers=bearer(other))).json()["data"][
        "items"
    ] == []
    assert (
        await client.get(f"/api/v1/cameras/{cam['id']}", headers=bearer(other))
    ).status_code == 403

    started = await client.post(f"/api/v1/cameras/{cam['id']}/start", headers=bearer(owner))
    assert started.json()["data"]["monitoringEnabled"] is True
    assert started.json()["data"]["status"] == "connecting"
    updated = await client.patch(
        f"/api/v1/cameras/{cam['id']}",
        headers=bearer(owner),
        json={"name": "Anna Salai Cam 2", "clearLocation": True},
    )
    assert updated.json()["data"]["name"] == "Anna Salai Cam 2"
    assert updated.json()["data"]["location"] is None

    summary = (await client.get("/api/v1/cameras/summary", headers=bearer(owner))).json()["data"]
    assert (summary["total"], summary["monitoring"], summary["idle"]) == (1, 1, 0)

    assert (
        await client.delete(f"/api/v1/cameras/{cam['id']}", headers=bearer(owner))
    ).status_code == 200
    assert (await client.get("/api/v1/cameras/summary", headers=bearer(owner))).json()["data"][
        "total"
    ] == 0


async def test_admin_links_camera_for_a_user(client: AsyncClient, make_user: UserFactory) -> None:
    admin, user = await make_user(role=UserRole.ADMIN), await make_user()
    assert (await client.get("/api/v1/admin/cameras", headers=bearer(user))).status_code == 403

    res = await client.post(
        "/api/v1/admin/cameras",
        headers=bearer(admin),
        json={
            "name": "Highway Cam",
            "streamUrl": "http://10.0.0.5/mjpeg",
            "ownerId": user.id_str,
            "monitoringEnabled": False,
        },
    )
    assert res.status_code == 201
    cam = res.json()["data"]
    assert cam["ownerId"] == user.id_str and cam["linkedBy"] == admin.id_str
    assert cam["owner"]["email"] == user.email

    # The user sees and controls the camera the admin linked for them.
    mine = (await client.get("/api/v1/cameras", headers=bearer(user))).json()["data"]
    assert [c["id"] for c in mine["items"]] == [cam["id"]]

    own = await client.post(
        "/api/v1/admin/cameras",
        headers=bearer(admin),
        json={
            "name": "Admin Cam",
            "streamUrl": "https://example.com/live.m3u8",
            "monitoringEnabled": False,
        },
    )
    assert own.json()["data"]["ownerId"] == admin.id_str
    missing = await client.post(
        "/api/v1/admin/cameras",
        headers=bearer(admin),
        json={"name": "Ghost", "streamUrl": RTSP, "ownerId": "000000000000000000000000"},
    )
    assert missing.status_code == 400

    everything = (await client.get("/api/v1/admin/cameras", headers=bearer(admin))).json()["data"]
    assert everything["pagination"]["totalItems"] == 2
    summary = (await client.get("/api/v1/admin/cameras/summary", headers=bearer(admin))).json()[
        "data"
    ]
    assert (summary["total"], summary["owners"]) == (2, 2)


async def test_stream_test_endpoint(
    client: AsyncClient, make_user: UserFactory, tmp_path: Path, file_sources: None
) -> None:
    user = await make_user()
    clip = _write_clip(tmp_path / "cam.mp4", [False] * 10)
    ok = await client.post("/api/v1/cameras/test", headers=bearer(user), json={"streamUrl": clip})
    assert ok.json()["data"]["reachable"] is True
    assert (ok.json()["data"]["width"], ok.json()["data"]["height"]) == (64, 48)

    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video" * 10)
    bad = await client.post(
        "/api/v1/cameras/test", headers=bearer(user), json={"streamUrl": str(broken)}
    )
    assert bad.json()["data"]["reachable"] is False and bad.json()["data"]["error"]


# ---------------------------------------------------------------------- live monitoring


async def test_live_camera_accident_alerts_owner_and_admins(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    tmp_path: Path,
    file_sources: None,
    stub_model: BrightFrameStub,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    for key, value in {
        "CAMERA_SAMPLE_FPS": 10.0,
        "CAMERA_WINDOW_SECONDS": 2.0,
        "CAMERA_MIN_HITS": 3,
        "CAMERA_ALERT_COOLDOWN_SECONDS": 3600,
    }.items():
        monkeypatch.setattr(settings, key, value)

    admin, owner = await make_user(role=UserRole.ADMIN), await make_user()
    clip = _write_clip(tmp_path / "junction.mp4", [10 <= i < 40 for i in range(50)])
    cam = (
        await client.post(
            "/api/v1/cameras",
            headers=bearer(owner),
            json={
                "name": "OMR Signal",
                "streamUrl": clip,
                "latitude": 12.9716,
                "longitude": 80.2207,
                "locationName": "OMR, Chennai",
            },
        )
    ).json()["data"]

    admin_feed = EventSink(admin.id_str, is_admin=True)
    owner_feed = EventSink(owner.id_str, is_admin=False)
    supervisor = CameraSupervisor(db)
    supervisor._loop = asyncio.get_running_loop()
    rival = CameraSupervisor(db)  # a second API process
    try:
        await supervisor.tick()
        await rival.tick()
        assert supervisor.is_leader and not rival.is_leader  # monitors run in one process only
        assert list(supervisor.monitors) and not rival.monitors

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if (
                await db["camera_incidents"].count_documents({})
                and await db["notifications"].count_documents({}) >= 2
            ):
                break
            await asyncio.sleep(0.2)
    finally:
        await supervisor.stop()
        await rival.stop()
        admin_feed.close()
        owner_feed.close()

    incidents = (await client.get("/api/v1/cameras/incidents", headers=bearer(owner))).json()[
        "data"
    ]
    assert incidents["pagination"]["totalItems"] == 1  # cooldown: one crash, one alert
    incident = incidents["items"][0]
    assert incident["cameraId"] == cam["id"] and incident["confidence"] == 0.87
    assert incident["location"] == {
        "latitude": 12.9716,
        "longitude": 80.2207,
        "name": "OMR, Chennai",
        "source": "camera",
    }
    assert incident["frameHits"] >= 3 and incident["status"] == "open"

    snapshot = await client.get(incident["snapshotPath"], headers=bearer(owner))
    assert snapshot.status_code == 200 and snapshot.headers["content-type"] == "image/jpeg"
    assert snapshot.content[:2] == b"\xff\xd8"  # JPEG magic

    camera = (await client.get(f"/api/v1/cameras/{cam['id']}", headers=bearer(owner))).json()[
        "data"
    ]
    assert camera["incidentCount"] == 1 and camera["lastIncidentAt"]

    # Notifications: one for the owner, one for the admin.
    for person in (owner, admin):
        badge = (
            await client.get("/api/v1/notifications/unread-count", headers=bearer(person))
        ).json()["data"]
        assert badge == {"unread": 1}
        note = (await client.get("/api/v1/notifications", headers=bearer(person))).json()["data"][
            "items"
        ][0]
        assert note["type"] == "camera_accident" and note["data"]["incidentId"] == incident["id"]
        assert "OMR Signal" in note["title"]

    # Live events: the owner's socket and the admin socket both got the incident and a notification.
    admin_events = {e["event"] for e in admin_feed.events()}
    owner_events = {e["event"] for e in owner_feed.events()}
    assert {"incident.detected", "notification.created", "camera.status"} <= admin_events
    assert {"incident.detected", "notification.created"} <= owner_events

    # Triage: the owner marks it as a false alarm; others cannot touch it.
    stranger = await make_user()
    assert (
        await client.get(f"/api/v1/cameras/incidents/{incident['id']}", headers=bearer(stranger))
    ).status_code == 403
    triaged = await client.patch(
        f"/api/v1/cameras/incidents/{incident['id']}",
        headers=bearer(owner),
        json={"status": "false_alarm", "note": "Car stalled, no crash"},
    )
    assert triaged.json()["data"]["status"] == "false_alarm"
    admin_view = (
        await client.get("/api/v1/admin/cameras/incidents", headers=bearer(admin))
    ).json()["data"]["items"][0]
    assert admin_view["owner"]["email"] == owner.email and admin_view["status"] == "false_alarm"


async def test_monitoring_waits_for_model(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.detection import model as model_module

    monkeypatch.setattr(model_module, "_model", None)
    owner = await make_user()
    cam = (
        await client.post(
            "/api/v1/cameras", headers=bearer(owner), json={"name": "Cam", "streamUrl": RTSP}
        )
    ).json()["data"]
    supervisor = CameraSupervisor(db)
    supervisor._loop = asyncio.get_running_loop()
    try:
        await supervisor.tick()
    finally:
        await supervisor.stop()
    data = (await client.get(f"/api/v1/cameras/{cam['id']}", headers=bearer(owner))).json()["data"]
    assert data["status"] == "waiting_model"
    summary = (await client.get("/api/v1/cameras/summary", headers=bearer(owner))).json()["data"]
    assert summary["monitoringAvailable"] is False


# ---------------------------------------------------------------------- notifications API


async def test_notification_inbox(
    client: AsyncClient, db: AsyncDatabase[MongoDocument], make_user: UserFactory
) -> None:
    from app.modules.notifications.models import NotificationType
    from app.modules.notifications.service import NotificationService

    admin, owner, other = (
        await make_user(role=UserRole.ADMIN),
        await make_user(),
        await make_user(),
    )
    service = NotificationService(db)
    for n in range(3):
        await service.notify_owner_and_admins(
            owner.id,
            kind=NotificationType.VIDEO_ACCIDENT,
            title=f"T{n}",
            message="m",
            data={"videoId": "abc"},
        )
    mine = (await client.get("/api/v1/notifications", headers=bearer(owner))).json()["data"]
    assert [i["title"] for i in mine["items"]] == ["T2", "T1", "T0"]
    assert (await client.get("/api/v1/notifications", headers=bearer(admin))).json()["data"][
        "pagination"
    ]["totalItems"] == 3
    assert (await client.get("/api/v1/notifications", headers=bearer(other))).json()["data"][
        "items"
    ] == []

    first = mine["items"][0]["id"]
    assert (
        await client.patch(f"/api/v1/notifications/{first}/read", headers=bearer(other))
    ).status_code == 404  # someone else's notification
    read = await client.patch(f"/api/v1/notifications/{first}/read", headers=bearer(owner))
    assert read.json()["data"]["isRead"] is True
    assert (
        await client.get("/api/v1/notifications?unreadOnly=true", headers=bearer(owner))
    ).json()["data"]["pagination"]["totalItems"] == 2
    await client.patch("/api/v1/notifications/read-all", headers=bearer(owner))
    assert (await client.get("/api/v1/notifications/unread-count", headers=bearer(owner))).json()[
        "data"
    ]["unread"] == 0
    assert (
        await client.delete(f"/api/v1/notifications/{first}", headers=bearer(owner))
    ).status_code == 200


async def test_video_accident_notifies_owner_and_admin(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    tmp_path: Path,
    stub_model: BrightFrameStub,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.detection import service as detection_service
    from tests.api.test_detection import _make_video

    monkeypatch.setattr(detection_service, "LOCAL_UPLOADS_DIR", tmp_path)
    admin, owner = await make_user(role=UserRole.ADMIN), await make_user()
    video = await _make_video(db, owner, tmp_path, [20 <= i < 40 for i in range(60)])
    await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(owner))
    for person in (owner, admin):
        items = (await client.get("/api/v1/notifications", headers=bearer(person))).json()["data"][
            "items"
        ]
        assert len(items) == 1 and items[0]["type"] == "video_accident"
        assert items[0]["data"]["videoId"] == video.id_str
