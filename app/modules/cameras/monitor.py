"""Live monitoring of one camera in a dedicated thread.

The thread drains the stream continuously with `grab()` (so frames never queue up and analysis
stays near real time) and decodes and analyses about CAMERA_SAMPLE_FPS frames per second.

An accident is confirmed only when CAMERA_MIN_HITS positive frames fall within
CAMERA_WINDOW_SECONDS. That filters out single-frame false positives, the main weakness of a
per-image detector. After an incident the camera is quiet for CAMERA_ALERT_COOLDOWN_SECONDS so one
crash does not produce dozens of alerts.

The thread never touches the database: it reports through callbacks, which the supervisor turns
into coroutines on the event loop.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from bson import ObjectId

from app.core.logging import get_logger
from app.modules.cameras.models import CameraStatus
from app.modules.cameras.streams import is_file_source, open_capture
from app.modules.detection.model import AccidentModel, Detection

logger = get_logger("camera_monitor")

HEARTBEAT_SECONDS = 10.0
SNAPSHOT_MAX_WIDTH = 960
SNAPSHOT_JPEG_QUALITY = 80
FILE_SOURCE_FALLBACK_FPS = 25.0


@dataclass(frozen=True)
class MonitorSettings:
    sample_fps: float
    confidence_threshold: float
    window_seconds: float
    min_hits: int
    cooldown_seconds: float
    reconnect_max_seconds: float


@dataclass(frozen=True)
class IncidentSignal:
    confidence: float
    frame_hits: int
    window_seconds: float
    snapshot_jpeg: bytes | None


@dataclass
class MonitorCallbacks:
    on_status: Callable[[CameraStatus, str | None], None]
    on_heartbeat: Callable[[], None]
    on_incident: Callable[[IncidentSignal], None]


class AccidentWindow:
    """Sliding-window confirmation + cooldown (pure logic, unit-tested without a camera)."""

    def __init__(self, settings: MonitorSettings, last_incident_age: float | None = None) -> None:
        self.settings = settings
        self.hits: deque[tuple[float, float]] = deque()
        self.best_frame: Any = None
        self.best_detections: list[Detection] = []
        self.best_confidence = 0.0
        # Keep the cooldown across monitor restarts: age of the camera's last incident.
        self.last_incident = (
            time.monotonic() - last_incident_age if last_incident_age is not None else -math.inf
        )

    def observe(self, now: float, frame: Any, detections: list[Detection]) -> IncidentSignal | None:
        """Record one analysed frame; return a signal when an accident is confirmed.

        The strongest frame of the window (with its own boxes) is kept for the snapshot.
        """
        window = self.settings.window_seconds
        confidence = max((d.confidence for d in detections), default=0.0)
        while self.hits and now - self.hits[0][0] > window:
            self.hits.popleft()
        if not self.hits:
            self.best_frame, self.best_detections, self.best_confidence = None, [], 0.0
        if confidence < self.settings.confidence_threshold:
            return None
        self.hits.append((now, confidence))
        if confidence > self.best_confidence:
            self.best_confidence = confidence
            self.best_frame = frame.copy() if hasattr(frame, "copy") else frame
            self.best_detections = detections
        if len(self.hits) < self.settings.min_hits:
            return None
        if now - self.last_incident < self.settings.cooldown_seconds:
            return None
        signal = IncidentSignal(
            confidence=round(max(c for _, c in self.hits), 4),
            frame_hits=len(self.hits),
            window_seconds=window,
            snapshot_jpeg=None,
        )
        self.last_incident = now
        self.hits.clear()
        return signal


def encode_snapshot(frame: Any, detections: list[Detection], threshold: float) -> bytes | None:
    """Annotated, downscaled JPEG of the incident frame."""
    try:
        import cv2

        image = frame.copy()
        for det in detections:
            if det.confidence >= threshold:
                x1, y1, x2, y2 = (int(v) for v in det.box)
                cv2.rectangle(image, (x1, y1), (x2, y2), (0, 0, 255), 3)
                cv2.putText(
                    image,
                    f"{det.class_name} {det.confidence:.2f}",
                    (x1, max(y1 - 10, 20)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.8,
                    (0, 0, 255),
                    2,
                )
        height, width = image.shape[:2]
        if width > SNAPSHOT_MAX_WIDTH:
            scale = SNAPSHOT_MAX_WIDTH / width
            image = cv2.resize(image, (SNAPSHOT_MAX_WIDTH, int(height * scale)))
        ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, SNAPSHOT_JPEG_QUALITY])
        return bytes(buffer) if ok else None
    except Exception:
        logger.warning("camera_snapshot_failed")
        return None


class CameraMonitor(threading.Thread):
    def __init__(
        self,
        *,
        camera_id: ObjectId,
        config_version: int,
        stream_url: str,
        model: AccidentModel,
        settings: MonitorSettings,
        callbacks: MonitorCallbacks,
        last_incident_age: float | None = None,
    ) -> None:
        super().__init__(name=f"camera-{camera_id}", daemon=True)
        self.camera_id = camera_id
        self.config_version = config_version
        self.stream_url = stream_url
        self.model = model
        self.settings = settings
        self.callbacks = callbacks
        self.window = AccidentWindow(settings, last_incident_age)
        self.stop_event = threading.Event()
        self._status: CameraStatus | None = None

    def stop(self) -> None:
        self.stop_event.set()

    def _set_status(self, status: CameraStatus, message: str | None = None) -> None:
        if status != self._status:
            self._status = status
            self.callbacks.on_status(status, message)

    def run(self) -> None:
        log = logger.bind(camera_id=str(self.camera_id))
        backoff = 1.0
        while not self.stop_event.is_set():
            self._set_status(CameraStatus.CONNECTING)
            capture = open_capture(self.stream_url)
            if capture is None:
                self._set_status(CameraStatus.OFFLINE, "Could not connect to the camera stream.")
                log.info("camera_connect_failed", retry_in=backoff)
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, self.settings.reconnect_max_seconds)
                continue
            backoff = 1.0
            try:
                self._watch(capture, log)
            except Exception:
                log.exception("camera_monitor_crashed")
                self._set_status(CameraStatus.ERROR, "Monitoring failed; retrying.")
                self.stop_event.wait(self.settings.reconnect_max_seconds)
            finally:
                capture.release()
        log.info("camera_monitor_stopped")

    def _watch(self, capture: Any, log: Any) -> None:
        import cv2

        is_file = is_file_source(self.stream_url)
        file_fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0) if is_file else 0.0
        frame_interval = 1.0 / (file_fps if 0 < file_fps < 1000 else FILE_SOURCE_FALLBACK_FPS)
        sample_interval = 1.0 / self.settings.sample_fps
        last_sample = -math.inf
        last_heartbeat = time.monotonic()
        rewound = False

        while not self.stop_event.is_set():
            if not capture.grab():
                if is_file and not rewound:  # demo file sources loop forever
                    capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    rewound = True
                    continue
                self._set_status(CameraStatus.OFFLINE, "The camera stream was interrupted.")
                log.info("camera_stream_lost")
                return
            rewound = False
            if is_file:
                self.stop_event.wait(frame_interval)  # play files at real-time speed
            now = time.monotonic()
            if now - last_sample < sample_interval:
                continue
            last_sample = now
            ok, frame = capture.retrieve()
            if not ok or frame is None:
                continue

            detections = self.model.detect_accidents(frame, self.settings.confidence_threshold)
            self._set_status(CameraStatus.ONLINE)
            best_frame, best_detections = self.window.best_frame, self.window.best_detections
            signal = self.window.observe(now, frame, detections)
            if signal is not None:
                if self.window.best_frame is not None:
                    best_frame, best_detections = (
                        self.window.best_frame,
                        self.window.best_detections,
                    )
                snapshot = encode_snapshot(
                    best_frame if best_frame is not None else frame,
                    best_detections or detections,
                    self.settings.confidence_threshold,
                )
                log.info(
                    "camera_accident_confirmed",
                    confidence=signal.confidence,
                    frame_hits=signal.frame_hits,
                )
                self.callbacks.on_incident(
                    IncidentSignal(
                        confidence=signal.confidence,
                        frame_hits=signal.frame_hits,
                        window_seconds=signal.window_seconds,
                        snapshot_jpeg=snapshot,
                    )
                )
            if now - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = now
                self.callbacks.on_heartbeat()
