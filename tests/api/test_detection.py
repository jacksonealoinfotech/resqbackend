"""Accident detection endpoints (real MongoDB, local video storage, test-only stub model)."""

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
    key = f"{owner.id_str}.mp4"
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
