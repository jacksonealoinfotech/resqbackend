"""Stream URL validation/masking and OpenCV capture helpers (blocking: call from threads)."""

import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.core.config import get_settings

ALLOWED_SCHEMES = ("rtsp", "rtsps", "http", "https")


class StreamError(Exception):
    """A stream cannot be used; `message` is safe to show to the camera owner."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def is_file_source(url: str) -> bool:
    return "://" not in url


def validate_stream_url(url: str) -> str:
    """Accept network camera URLs (and local files only when explicitly enabled for demos)."""
    url = url.strip()
    if is_file_source(url):
        if not get_settings().CAMERA_ALLOW_FILE_SOURCES:
            raise ValueError("Use an rtsp://, rtsps://, http:// or https:// camera URL.")
        path = Path(url).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise ValueError("File sources must be an absolute path to an existing video file.")
        return str(path)
    parts = urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.hostname:
        raise ValueError("Use an rtsp://, rtsps://, http:// or https:// camera URL.")
    return url


def mask_stream_url(url: str) -> str:
    """Hide credentials: rtsp://admin:secret@cam/1 -> rtsp://admin:****@cam/1."""
    if is_file_source(url):
        return f"file://{Path(url).name}"
    parts = urlsplit(url)
    if parts.password is None and parts.username is None:
        return url
    user = parts.username or ""
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    netloc = f"{user}:****@{host}" if parts.password is not None else f"{user}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


def open_capture(url: str) -> Any:
    """Open a capture with connect/read timeouts. Returns None if it cannot be opened."""
    import cv2

    timeout_ms = get_settings().CAMERA_OPEN_TIMEOUT_SECONDS * 1000
    if is_file_source(url):
        capture = cv2.VideoCapture(url)
    else:
        capture = cv2.VideoCapture(
            url,
            cv2.CAP_FFMPEG,
            [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
                timeout_ms,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC,
                timeout_ms,
            ],
        )
    if not capture.isOpened():
        capture.release()
        return None
    return capture


def probe_stream(url: str) -> dict[str, Any]:
    """Connect, read one frame and report its properties. Raises StreamError."""
    import cv2

    started = time.monotonic()
    capture = open_capture(url)
    if capture is None:
        raise StreamError("Could not connect to the camera stream.")
    try:
        ok, frame = capture.read()
        if not ok or frame is None:
            raise StreamError("Connected, but no video frame was received.")
        height, width = frame.shape[:2]
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
        return {
            "width": int(width),
            "height": int(height),
            "fps": round(fps, 2) if 0 < fps < 1000 else None,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    finally:
        capture.release()
