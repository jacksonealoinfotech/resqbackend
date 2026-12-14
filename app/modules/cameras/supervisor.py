"""Runs camera monitors in exactly one API process and keeps them in sync with the database.

Every process runs this loop, but only the holder of the `camera-monitor` lease (a MongoDB
document renewed every few seconds) starts monitors. If that process dies, its lease expires and
another process takes over. With several uvicorn workers a camera is therefore never analysed
twice and never raises duplicate alerts.

The loop reconciles desired state from the `cameras` collection, so enabling, disabling, editing or
unlinking a camera through any process takes effect within RECONCILE_SECONDS, with no cross-process
messaging needed.
"""

import asyncio
import concurrent.futures
import contextlib
import os
import uuid
from collections.abc import Coroutine
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.core.config import get_settings
from app.core.logging import get_logger
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.cameras.models import CameraDocument, CameraStatus
from app.modules.cameras.monitor import (
    CameraMonitor,
    IncidentSignal,
    MonitorCallbacks,
    MonitorSettings,
)
from app.modules.cameras.repository import CameraRepository, LeaseRepository
from app.modules.cameras.service import CameraService, camera_age
from app.modules.detection import model as accident_model

logger = get_logger("camera_supervisor")

LEASE_NAME = "camera-monitor"
LEASE_TTL_SECONDS = 30.0
RECONCILE_SECONDS = 5.0
STOP_JOIN_SECONDS = 5.0


class CameraSupervisor:
    def __init__(self, db: AsyncDatabase[MongoDocument]) -> None:
        self.db = db
        self.cameras = CameraRepository(db)
        self.leases = LeaseRepository(db)
        self.holder = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.monitors: dict[ObjectId, CameraMonitor] = {}
        self.is_leader = False
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: set[concurrent.futures.Future[Any]] = set()

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if not get_settings().CAMERA_MONITORING_ENABLED:
            logger.info("camera_monitoring_disabled_by_config")
            return
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._run(), name="camera-supervisor")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._stop_all()
        if self.is_leader:
            with contextlib.suppress(Exception):
                await self.leases.release(LEASE_NAME, self.holder)
            self.is_leader = False

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("camera_supervisor_tick_failed")
            await asyncio.sleep(RECONCILE_SECONDS)

    async def tick(self) -> None:
        """One iteration: renew/acquire leadership, then reconcile monitors."""
        leader = await self.leases.acquire(LEASE_NAME, self.holder, LEASE_TTL_SECONDS)
        if leader != self.is_leader:
            logger.info("camera_supervisor_leadership", leader=leader, holder=self.holder)
            self.is_leader = leader
        if not leader:
            await self._stop_all()
            return
        await self.reconcile()

    # ------------------------------------------------------------------ reconciliation

    async def reconcile(self) -> None:
        settings = get_settings()
        desired = await self.cameras.monitored()
        desired_ids = {c.id for c in desired}

        for camera_id in [cid for cid in self.monitors if cid not in desired_ids]:
            await self._stop(camera_id)

        model = self._model()
        if model is None:
            await self._stop_all()
            for camera in desired:
                await self._status(
                    camera, CameraStatus.WAITING_MODEL, "No accident model is installed."
                )
            return

        for index, camera in enumerate(desired):
            running = self.monitors.get(camera.id)
            if running is not None and not running.is_alive():
                self.monitors.pop(camera.id, None)
                running = None
            if running is not None and running.config_version != camera.config_version:
                await self._stop(camera.id)  # stream URL changed
                running = None
            if running is not None:
                continue
            if index >= settings.CAMERA_MAX_MONITORED:
                await self._status(
                    camera,
                    CameraStatus.ERROR,
                    f"Monitoring capacity reached ({settings.CAMERA_MAX_MONITORED} cameras).",
                )
                continue
            self._launch(camera, model)

    def _model(self) -> accident_model.AccidentModel | None:
        try:
            return accident_model.get_accident_model()
        except accident_model.ModelUnavailableError:
            return None

    def _launch(self, camera: CameraDocument, model: accident_model.AccidentModel) -> None:
        settings = get_settings()
        monitor = CameraMonitor(
            camera_id=camera.id,
            config_version=camera.config_version,
            stream_url=camera.stream_url,
            model=model,
            settings=MonitorSettings(
                sample_fps=settings.CAMERA_SAMPLE_FPS,
                confidence_threshold=settings.ACCIDENT_CONF_THRESHOLD,
                window_seconds=settings.CAMERA_WINDOW_SECONDS,
                min_hits=settings.CAMERA_MIN_HITS,
                cooldown_seconds=settings.CAMERA_ALERT_COOLDOWN_SECONDS,
                reconnect_max_seconds=settings.CAMERA_RECONNECT_MAX_SECONDS,
            ),
            callbacks=self._callbacks(camera.id, model.name),
            last_incident_age=camera_age(camera),
        )
        self.monitors[camera.id] = monitor
        monitor.start()
        logger.info("camera_monitor_started", camera_id=camera.id_str)

    async def _stop(self, camera_id: ObjectId) -> None:
        monitor = self.monitors.pop(camera_id, None)
        if monitor is None:
            return
        monitor.stop()
        await asyncio.to_thread(monitor.join, STOP_JOIN_SECONDS)

    async def _stop_all(self) -> None:
        for camera_id in list(self.monitors):
            await self._stop(camera_id)

    # ------------------------------------------------------------------ thread -> loop bridge

    def _submit(self, coroutine: Coroutine[Any, Any, Any]) -> None:
        """Run a coroutine on the event loop from a monitor thread (fire and forget)."""
        if self._loop is None or self._loop.is_closed():
            coroutine.close()
            return
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        self._pending.add(future)
        future.add_done_callback(self._pending.discard)

    def _callbacks(self, camera_id: ObjectId, model_name: str) -> MonitorCallbacks:
        return MonitorCallbacks(
            on_status=lambda status, message: self._submit(
                self._on_status(camera_id, status, message)
            ),
            on_heartbeat=lambda: self._submit(self.cameras.touch(camera_id)),
            on_incident=lambda signal: self._submit(
                self._on_incident(camera_id, signal, model_name)
            ),
        )

    async def _on_status(
        self, camera_id: ObjectId, status: CameraStatus, message: str | None
    ) -> None:
        camera = await self.cameras.get_by_id(camera_id)
        if camera is not None:
            await self._status(camera, status, message)

    async def _status(
        self, camera: CameraDocument, status: CameraStatus, message: str | None
    ) -> None:
        changed = await self.cameras.set_status(camera.id, status, message)
        if changed is not None and status != CameraStatus.CONNECTING:
            await publish_event(
                RealtimeEvent.CAMERA_STATUS,
                camera.id,
                {
                    "cameraId": camera.id,
                    "name": camera.name,
                    "status": status.value,
                    "message": message,
                },
                users=[camera.owner_id],
            )

    async def _on_incident(
        self, camera_id: ObjectId, signal: IncidentSignal, model_name: str
    ) -> None:
        camera = await self.cameras.get_by_id(camera_id)
        if camera is None or not camera.monitoring_enabled:
            return  # unlinked or switched off while the frame was being analysed
        try:
            await CameraService(self.db).create_incident(camera, signal, model_name)
        except Exception:
            logger.exception("camera_incident_failed", camera_id=str(camera_id))


_supervisor: CameraSupervisor | None = None


def start_camera_supervisor(db: AsyncDatabase[MongoDocument]) -> CameraSupervisor:
    global _supervisor
    _supervisor = CameraSupervisor(db)
    _supervisor.start()
    return _supervisor


async def stop_camera_supervisor() -> None:
    global _supervisor
    if _supervisor is not None:
        await _supervisor.stop()
        _supervisor = None
