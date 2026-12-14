"""Accident detection endpoints (real MongoDB, local video storage, test-only stub model)."""

import uuid
from pathlib import Path
from typing import Any, ClassVar

import cv2
import numpy as np
import pytest
from httpx import AsyncClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.modules.detection import model as model_module
from app.modules.detection import service as service_module
from app.modules.detection.model import Detection
from app.modules.users.models import UserDocument
from app.modules.videos.models import VideoDocument
from app.modules.videos.repository import VideoRepository
from tests.conftest import UserFactory, bearer


class BrightFrameStub:
    """Stands in for trained weights in tests: bright frames count as 'accident'."""

    name = "stub.pt"
    model_card: ClassVar[dict[str, str]] = {"dataset": "test-fixture"}
    class_names: ClassVar[dict[int, str]] = {0: "accident", 1: "vehicle"}
    accident_class_ids: ClassVar[frozenset[int]] = frozenset({0})
    device = ""

    def detect_accidents(self, frame: Any, min_confidence: float) -> list[Detection]:
        if float(frame.mean()) > 128:
            return [Detection("accident", 0.87, (0.0, 0.0, 5.0, 5.0))]
        return []


@pytest.fixture
def uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(service_module, "LOCAL_UPLOADS_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def stub_model(monkeypatch: pytest.MonkeyPatch) -> BrightFrameStub:
    stub = BrightFrameStub()
    monkeypatch.setattr(model_module, "_model", stub)
    return stub


async def _make_video(
    db: AsyncDatabase[MongoDocument], owner: UserDocument, uploads: Path, bright: list[bool]
) -> VideoDocument:
    key = f"{uuid.uuid4().hex}.mp4"
    writer = cv2.VideoWriter(str(uploads / key), cv2.VideoWriter.fourcc(*"mp4v"), 10, (32, 24))
    for is_bright in bright:
        writer.write(np.full((24, 32, 3), 255 if is_bright else 0, dtype=np.uint8))
    writer.release()
    video = VideoDocument(
        owner_id=owner.id,
        filename="clip.mp4",
        content_type="video/mp4",
        size_bytes=(uploads / key).stat().st_size,
        storage_key=key,
        url=f"/uploads/{key}",
        uploaded_at=utc_now(),
    )
    return await VideoRepository(db).insert(video)


async def test_detect_then_read_results(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    user = await make_user()
    video = await _make_video(db, user, uploads, [20 <= i < 40 for i in range(60)])

    assert (
        await client.get(f"/api/v1/videos/{video.id_str}/results", headers=bearer(user))
    ).status_code == 404
    fresh = (await client.get(f"/api/v1/videos/{video.id_str}", headers=bearer(user))).json()
    assert fresh["data"]["detectionStatus"] is None
    assert fresh["data"]["isDetectionCompleted"] is False

    started = await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(user))
    assert started.status_code == 202
    assert started.json()["data"]["detectionStatus"] == "pending"

    # ASGITransport runs background tasks before returning, so the job is finished here.
    res = await client.get(f"/api/v1/videos/{video.id_str}/results", headers=bearer(user))
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["detectionStatus"] == "completed"
    assert data["accidentDetected"] is True
    assert data["confidenceScore"] == 0.87
    assert len(data["accidentTimestamps"]) == 1
    event = data["accidentTimestamps"][0]
    assert 1.9 <= event["startSeconds"] <= 2.1
    assert 3.7 <= event["endSeconds"] <= 4.0
    assert data["videoId"] == video.id_str and data["userId"] == user.id_str
    assert data["modelName"] == "stub.pt"

    listed = await client.get("/api/v1/videos/my-videos", headers=bearer(user))
    item = listed.json()["data"]["items"][0]
    assert item["detectionStatus"] == "completed"
    assert item["isDetectionCompleted"] is True
    assert item["accidentDetected"] is True


async def test_corrupted_video_is_marked_failed(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    user = await make_user()
    video = await _make_video(db, user, uploads, [False] * 5)
    (uploads / video.storage_key).write_bytes(b"garbage" * 50)

    await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(user))
    data = (
        await client.get(f"/api/v1/videos/{video.id_str}/results", headers=bearer(user))
    ).json()["data"]
    assert data["detectionStatus"] == "failed"
    assert "corrupted" in data["errorMessage"]


async def test_other_users_video_is_forbidden(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    owner, intruder = await make_user(), await make_user()
    video = await _make_video(db, owner, uploads, [False] * 5)
    for method, path in (("POST", "detect"), ("GET", "results")):
        r = await client.request(
            method, f"/api/v1/videos/{video.id_str}/{path}", headers=bearer(intruder)
        )
        assert r.status_code == 403
    assert (await client.post(f"/api/v1/videos/{video.id_str}/detect")).status_code == 401


async def test_missing_model_returns_503_and_stores_nothing(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_module, "_model", None)
    user = await make_user()
    video = await _make_video(db, user, uploads, [False] * 5)
    r = await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(user))
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "MODEL_UNAVAILABLE"
    assert await db["accident_detections"].count_documents({}) == 0


async def test_accident_gets_default_chennai_location_and_result_is_kept(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    user = await make_user()
    crash = await _make_video(db, user, uploads, [20 <= i < 40 for i in range(60)])

    await client.post(f"/api/v1/videos/{crash.id_str}/detect", headers=bearer(user))
    first = (
        await client.get(f"/api/v1/videos/{crash.id_str}/results", headers=bearer(user))
    ).json()["data"]
    assert first["location"] == {
        "latitude": 13.0827,
        "longitude": 80.2707,
        "name": "Chennai, Tamil Nadu, India",
        "source": "default",
    }
    stored = await db["accident_detections"].find_one({"video_id": crash.id})
    assert stored is not None
    assert stored["location"] == {"type": "Point", "coordinates": [80.2707, 13.0827]}

    # Asking again returns the saved record instead of re-processing.
    again = await client.post(f"/api/v1/videos/{crash.id_str}/detect", headers=bearer(user))
    assert again.status_code == 200
    assert again.json()["data"]["id"] == first["id"]
    assert again.json()["data"]["completedAt"] == first["completedAt"]

    forced = await client.post(
        f"/api/v1/videos/{crash.id_str}/detect?force=true", headers=bearer(user)
    )
    assert forced.status_code == 202


async def test_no_accident_has_no_location(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    user = await make_user()
    calm = await _make_video(db, user, uploads, [False] * 30)
    await client.post(f"/api/v1/videos/{calm.id_str}/detect", headers=bearer(user))
    data = (await client.get(f"/api/v1/videos/{calm.id_str}/results", headers=bearer(user))).json()[
        "data"
    ]
    assert data["detectionStatus"] == "completed"
    assert data["accidentDetected"] is False
    assert data["location"] is None


async def test_admin_dashboard_endpoints(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    from app.common.enums import UserRole

    admin = await make_user(role=UserRole.ADMIN)
    alice, bob = await make_user(), await make_user()
    crash = await _make_video(db, alice, uploads, [20 <= i < 40 for i in range(60)])
    calm = await _make_video(db, bob, uploads, [False] * 30)
    for owner, video in ((alice, crash), (bob, calm)):
        await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(owner))

    # Regular users cannot reach the admin API.
    assert (await client.get("/api/v1/admin/detections", headers=bearer(alice))).status_code == 403

    listing = await client.get("/api/v1/admin/detections", headers=bearer(admin))
    assert listing.status_code == 200
    page = listing.json()["data"]
    assert page["pagination"]["totalItems"] == 2
    by_video = {item["videoId"]: item for item in page["items"]}
    crash_item = by_video[crash.id_str]
    assert crash_item["user"]["email"] == alice.email
    assert crash_item["video"]["filename"] == "clip.mp4"
    assert "passwordHash" not in crash_item["user"] and "password_hash" not in crash_item["user"]

    only_accidents = await client.get(
        "/api/v1/admin/detections?accidentDetected=true", headers=bearer(admin)
    )
    assert [i["videoId"] for i in only_accidents.json()["data"]["items"]] == [crash.id_str]

    # Everything the admin list screen shows.
    assert crash_item["accidentCount"] == 1
    assert crash_item["firstAccidentSeconds"] is not None
    assert crash_item["processingSeconds"] is not None
    assert crash_item["video"]["contentType"] == "video/mp4"
    assert crash_item["video"]["sizeBytes"] > 0
    assert crash_item["user"]["role"] == alice.role.value
    assert crash_item["user"]["accountStatus"] == alice.account_status.value
    assert crash_item["alerts"]["sent"] == 2  # owner + the admin
    assert crash_item["alerts"]["read"] == 0
    assert by_video[calm.id_str]["alerts"] is None
    assert by_video[calm.id_str]["accidentCount"] == 0

    searched = await client.get(
        "/api/v1/admin/detections", params={"search": bob.email.upper()}, headers=bearer(admin)
    )
    assert [i["videoId"] for i in searched.json()["data"]["items"]] == [calm.id_str]
    by_id = await client.get(
        "/api/v1/admin/detections", params={"search": crash.id_str}, headers=bearer(admin)
    )
    assert [i["videoId"] for i in by_id.json()["data"]["items"]] == [crash.id_str]
    no_match = await client.get(
        "/api/v1/admin/detections", params={"search": "nothing-like-this"}, headers=bearer(admin)
    )
    assert no_match.json()["data"]["items"] == []
    by_confidence = await client.get(
        "/api/v1/admin/detections?sort=confidence", headers=bearer(admin)
    )
    assert by_confidence.json()["data"]["items"][0]["videoId"] == crash.id_str

    detail = await client.get(f"/api/v1/admin/detections/{crash_item['id']}", headers=bearer(admin))
    assert detail.status_code == 200
    assert detail.json()["data"]["accidentTimestamps"]

    stats = (await client.get("/api/v1/admin/detections/stats", headers=bearer(admin))).json()
    assert stats["data"] == {
        "total": 2,
        "pending": 0,
        "processing": 0,
        "completed": 2,
        "failed": 0,
        "accidents": 1,
        "noAccidents": 1,
        "users": 2,
    }

    points = (await client.get("/api/v1/admin/detections/map", headers=bearer(admin))).json()
    assert len(points["data"]) == 1
    point = points["data"][0]
    assert (point["latitude"], point["longitude"]) == (13.0827, 80.2707)
    assert point["videoId"] == crash.id_str and point["accidentCount"] == 1

    missing = await client.get(
        "/api/v1/admin/detections/000000000000000000000000", headers=bearer(admin)
    )
    assert missing.status_code == 404


async def test_ongoing_lists(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
) -> None:
    from app.common.enums import UserRole
    from app.modules.detection.models import DetectionDocument, DetectionStatus

    admin = await make_user(role=UserRole.ADMIN)
    alice, bob = await make_user(), await make_user()
    a_video = await _make_video(db, alice, uploads, [False] * 5)
    b_video = await _make_video(db, bob, uploads, [False] * 5)
    for owner, video, state in (
        (alice, a_video, DetectionStatus.PROCESSING),
        (bob, b_video, DetectionStatus.PENDING),
    ):
        doc = DetectionDocument(video_id=video.id, user_id=owner.id, detection_status=state)
        await db["accident_detections"].insert_one(doc.to_document())
    finished = await make_user()
    f_video = await _make_video(db, finished, uploads, [False] * 5)
    done = DetectionDocument(
        video_id=f_video.id, user_id=finished.id, detection_status=DetectionStatus.COMPLETED
    )
    await db["accident_detections"].insert_one(done.to_document())

    mine = (await client.get("/api/v1/detections/ongoing", headers=bearer(alice))).json()["data"]
    assert [i["videoId"] for i in mine["items"]] == [a_video.id_str]
    assert mine["items"][0]["detectionStatus"] == "processing"
    assert mine["items"][0]["video"]["filename"] == "clip.mp4"

    assert (
        await client.get("/api/v1/admin/detections/ongoing", headers=bearer(alice))
    ).status_code == 403
    everyone = (await client.get("/api/v1/admin/detections/ongoing", headers=bearer(admin))).json()[
        "data"
    ]
    assert [i["videoId"] for i in everyone["items"]] == [a_video.id_str, b_video.id_str]
    assert everyone["items"][1]["user"]["email"] == bob.email

    only_bob = (
        await client.get(
            f"/api/v1/admin/detections/ongoing?userId={bob.id_str}", headers=bearer(admin)
        )
    ).json()["data"]
    assert only_bob["pagination"]["totalItems"] == 1
    assert (await client.get("/api/v1/detections/ongoing")).status_code == 401


async def test_my_detection_results_list(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    alice, bob = await make_user(), await make_user()
    a_video = await _make_video(db, alice, uploads, [20 <= i < 40 for i in range(60)])
    b_video = await _make_video(db, bob, uploads, [False] * 10)
    for owner, video in ((alice, a_video), (bob, b_video)):
        await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(owner))

    mine = (await client.get("/api/v1/detections", headers=bearer(alice))).json()["data"]
    assert mine["pagination"]["totalItems"] == 1
    item = mine["items"][0]
    assert item["videoId"] == a_video.id_str
    assert item["accidentDetected"] is True
    assert item["video"]["filename"] == "clip.mp4"

    # Filters apply, and another user's video id never leaks into the caller's list.
    none = await client.get("/api/v1/detections?accidentDetected=false", headers=bearer(alice))
    assert none.json()["data"]["items"] == []
    other = await client.get(f"/api/v1/detections?videoId={b_video.id_str}", headers=bearer(alice))
    assert other.json()["data"]["items"] == []
    assert (
        await client.get("/api/v1/detections?userId=" + bob.id_str, headers=bearer(alice))
    ).json()["data"]["pagination"]["totalItems"] == 1  # userId is ignored for users
    assert (await client.get("/api/v1/detections")).status_code == 401


async def test_user_dashboard(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    from app.modules.detection.models import DetectionDocument, DetectionStatus

    alice, bob = await make_user(), await make_user()
    crash = await _make_video(db, alice, uploads, [20 <= i < 40 for i in range(60)])
    calm = await _make_video(db, alice, uploads, [False] * 20)
    await _make_video(db, alice, uploads, [False] * 5)  # never checked
    busy = await _make_video(db, alice, uploads, [False] * 5)
    for video in (crash, calm):
        await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(alice))
    running = DetectionDocument(
        video_id=busy.id, user_id=alice.id, detection_status=DetectionStatus.PROCESSING
    )
    await db["accident_detections"].insert_one(running.to_document())

    res = await client.get("/api/v1/detections/dashboard", headers=bearer(alice))
    assert res.status_code == 200
    data = res.json()["data"]
    summary = data["summary"]
    assert {k: summary[k] for k in summary if k != "lastCompletedAt"} == {
        "totalVideos": 4,
        "uncheckedVideos": 1,
        "totalChecks": 3,
        "completed": 2,
        "failed": 0,
        "ongoing": 1,
        "accidentsDetected": 1,
        "noAccidents": 1,
        "accidentEvents": 1,
        "highestConfidence": 0.87,
    }
    assert summary["lastCompletedAt"] is not None

    assert {i["videoId"] for i in data["recentCompleted"]} == {crash.id_str, calm.id_str}
    accident = data["recentAccidents"][0]
    assert accident["videoId"] == crash.id_str
    assert accident["accidentTimestamps"] and accident["location"]["name"].startswith("Chennai")
    assert accident["video"]["filename"] == "clip.mp4"
    assert [i["videoId"] for i in data["ongoing"]] == [busy.id_str]
    assert [p["videoId"] for p in data["accidentLocations"]] == [crash.id_str]

    assert len(data["activity"]) == 7 and data["timezone"] == "Asia/Kolkata"
    assert data["activity"][-1]["checks"] == 3 and data["activity"][-1]["accidents"] == 1
    assert sum(day["checks"] for day in data["activity"][:-1]) == 0

    # Another user's dashboard is empty, and bad parameters are rejected.
    other = (await client.get("/api/v1/detections/dashboard", headers=bearer(bob))).json()
    assert other["data"]["summary"]["totalChecks"] == 0
    assert other["data"]["recentCompleted"] == []
    bad_tz = await client.get("/api/v1/detections/dashboard?tz=Mars/Base", headers=bearer(bob))
    assert bad_tz.status_code == 400
    assert (await client.get("/api/v1/detections/dashboard")).status_code == 401


async def test_accident_locations_map_for_users(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    alice, bob, carol = await make_user(), await make_user(), await make_user()
    a_crash = await _make_video(db, alice, uploads, [20 <= i < 40 for i in range(60)])
    b_crash = await _make_video(db, bob, uploads, [20 <= i < 40 for i in range(60)])
    b_calm = await _make_video(db, bob, uploads, [False] * 20)
    for owner, video in ((alice, a_crash), (bob, b_crash), (bob, b_calm)):
        await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(owner))

    res = await client.get("/api/v1/detections/map", headers=bearer(alice))
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["total"] == 2  # the no-accident video is not a marker
    by_owner = {loc["isMine"]: loc for loc in data["locations"]}
    own, others = by_owner[True], by_owner[False]
    assert (own["latitude"], own["longitude"]) == (13.0827, 80.2707)
    assert own["videoId"] == a_crash.id_str
    assert others["videoId"] is None  # another user's accident stays anonymous
    assert set(others) == {
        "id",
        "latitude",
        "longitude",
        "locationName",
        "locationSource",
        "confidenceScore",
        "accidentCount",
        "detectedAt",
        "isMine",
        "videoId",
    }

    only_mine = (
        await client.get("/api/v1/detections/map?mine=true", headers=bearer(alice))
    ).json()["data"]
    assert [loc["videoId"] for loc in only_mine["locations"]] == [a_crash.id_str]

    # A user with no uploads still sees everyone's accidents.
    seen = (await client.get("/api/v1/detections/map", headers=bearer(carol))).json()["data"]
    assert seen["total"] == 2 and not any(loc["isMine"] for loc in seen["locations"])

    limited = (await client.get("/api/v1/detections/map?limit=1", headers=bearer(carol))).json()[
        "data"
    ]
    assert limited["total"] == 2 and len(limited["locations"]) == 1
    assert (await client.get("/api/v1/detections/map")).status_code == 401


async def test_admin_dashboard(
    client: AsyncClient,
    db: AsyncDatabase[MongoDocument],
    make_user: UserFactory,
    uploads: Path,
    stub_model: BrightFrameStub,
) -> None:
    from app.common.enums import UserRole
    from app.modules.detection.models import DetectionDocument, DetectionStatus

    admin = await make_user(role=UserRole.ADMIN)
    alice, bob, idle = await make_user(), await make_user(), await make_user()
    a1 = await _make_video(db, alice, uploads, [20 <= i < 40 for i in range(60)])
    a2 = await _make_video(db, alice, uploads, [20 <= i < 40 for i in range(60)])
    b1 = await _make_video(db, bob, uploads, [False] * 20)
    b2 = await _make_video(db, bob, uploads, [False] * 5)
    await _make_video(db, idle, uploads, [False] * 5)  # never checked
    for owner, video in ((alice, a1), (alice, a2), (bob, b1)):
        await client.post(f"/api/v1/videos/{video.id_str}/detect", headers=bearer(owner))
    (uploads / b2.storage_key).write_bytes(b"broken" * 20)
    await client.post(f"/api/v1/videos/{b2.id_str}/detect", headers=bearer(bob))  # fails
    c_video = await _make_video(db, idle, uploads, [False] * 5)
    queued = DetectionDocument(
        video_id=c_video.id, user_id=idle.id, detection_status=DetectionStatus.PENDING
    )
    await db["accident_detections"].insert_one(queued.to_document())

    assert (
        await client.get("/api/v1/admin/detections/dashboard", headers=bearer(alice))
    ).status_code == 403
    res = await client.get("/api/v1/admin/detections/dashboard", headers=bearer(admin))
    assert res.status_code == 200
    data = res.json()["data"]

    summary = data["summary"]
    assert {k: v for k, v in summary.items() if k != "lastCompletedAt"} == {
        "totalVideos": 6,
        "uncheckedVideos": 1,
        "totalChecks": 5,
        "completed": 3,
        "failed": 1,
        "ongoing": 1,
        "pending": 1,
        "processing": 0,
        "accidentsDetected": 2,
        "noAccidents": 1,
        "accidentEvents": 2,
        "highestConfidence": 0.87,
        "totalUsers": 3,
        "activeUsers": 3,
        "usersWithAccidents": 1,
        "accidentRate": 0.6667,
    }

    model = data["model"]
    assert model["available"] is True and model["accidentClasses"] == ["accident"]
    assert model["dataset"] == "test-fixture"

    assert {i["videoId"] for i in data["recentAccidents"]} == {a1.id_str, a2.id_str}
    assert data["recentAccidents"][0]["user"]["email"] == alice.email
    assert len(data["recentCompleted"]) == 3
    assert [i["videoId"] for i in data["recentFailed"]] == [b2.id_str]
    assert data["recentFailed"][0]["errorMessage"]
    assert [i["videoId"] for i in data["ongoing"]] == [c_video.id_str]

    top = data["topReporters"][0]
    assert (top["userId"], top["accidents"], top["checks"]) == (alice.id_str, 2, 2)
    assert top["email"] == alice.email
    assert len(data["accidentLocations"]) == 2
    today = data["activity"][-1]
    assert (today["checks"], today["accidents"], today["failed"]) == (5, 2, 1)

    # Full detection list on the dashboard: all five checks, with every detail.
    listing = data["detections"]
    assert listing["pagination"]["totalItems"] == 5
    assert len(listing["items"]) == 5
    accident_item = next(i for i in listing["items"] if i["videoId"] == a1.id_str)
    assert accident_item["accidentCount"] == 1
    assert accident_item["alerts"]["sent"] == 2  # alice + the admin
    assert accident_item["video"]["contentType"] == "video/mp4"

    # List params narrow only the list; the summary stays system-wide.
    narrowed = await client.get(
        "/api/v1/admin/detections/dashboard",
        params={"search": bob.email, "status": "failed", "pageSize": 1},
        headers=bearer(admin),
    )
    narrowed_data = narrowed.json()["data"]
    assert [i["videoId"] for i in narrowed_data["detections"]["items"]] == [b2.id_str]
    assert narrowed_data["detections"]["pagination"]["pageSize"] == 1
    assert narrowed_data["summary"]["totalChecks"] == 5


async def test_admin_dashboard_reports_missing_model(
    client: AsyncClient, make_user: UserFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.common.enums import UserRole

    monkeypatch.setattr(model_module, "_model", None)
    monkeypatch.setattr(model_module, "_load_error", "weights file not found")
    admin = await make_user(role=UserRole.ADMIN)
    data = (await client.get("/api/v1/admin/detections/dashboard", headers=bearer(admin))).json()[
        "data"
    ]
    assert data["model"]["available"] is False
    assert data["model"]["reason"] == "weights file not found"
    assert data["summary"]["totalChecks"] == 0 and data["activity"][-1]["checks"] == 0
