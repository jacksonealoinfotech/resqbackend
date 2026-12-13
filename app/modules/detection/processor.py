"""Frame-by-frame video analysis with OpenCV. Synchronous: run it in a worker thread.

Only one decoded frame is held in memory at a time. Frames between samples are skipped with
`grab()` (demux without full decode), and the capture/writer are always released.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.logging import get_logger
from app.modules.detection.model import AccidentModel, Detection

logger = get_logger("accident_processor")

# Inference keeps low-scoring boxes too, so a "no accident" result can still report the highest
# accident score seen. The decision itself always uses the configured threshold.
REPORT_FLOOR_CONFIDENCE = 0.05
FALLBACK_FPS = 25.0


class VideoProcessingError(Exception):
    """Processing failed; `message` is safe to show to the video owner."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class UnreadableVideoError(VideoProcessingError):
    pass


class InferenceError(VideoProcessingError):
    pass


@dataclass(frozen=True)
class DetectionParams:
    confidence_threshold: float
    sample_fps: float
    event_gap_seconds: float
    min_hits: int


@dataclass(frozen=True)
class AccidentEvent:
    start_seconds: float
    end_seconds: float
    peak_confidence: float
    peak_seconds: float
    hit_count: int


@dataclass
class AnalysisResult:
    accident_detected: bool
    confidence_score: float
    events: list[AccidentEvent]
    duration_seconds: float
    video_fps: float
    frames_analyzed: int
    frame_stride: int
    max_frame_confidence: float
    annotated_video_path: Path | None = None
    annotated_content_type: str | None = None
    warnings: list[str] = field(default_factory=list)


def group_events(
    hits: list[tuple[float, float]], *, gap_seconds: float, min_hits: int
) -> list[AccidentEvent]:
    """Merge positive frames `(timestamp, confidence)` into events and drop weak ones.

    Consecutive hits no more than `gap_seconds` apart belong to the same event. Events supported
    by fewer than `min_hits` frames are discarded as likely false positives.
    """
    events: list[AccidentEvent] = []
    group: list[tuple[float, float]] = []

    def flush() -> None:
        if len(group) >= min_hits:
            peak_ts, peak_conf = max(group, key=lambda h: h[1])
            events.append(
                AccidentEvent(
                    start_seconds=round(group[0][0], 3),
                    end_seconds=round(group[-1][0], 3),
                    peak_confidence=round(peak_conf, 4),
                    peak_seconds=round(peak_ts, 3),
                    hit_count=len(group),
                )
            )

    for ts, conf in sorted(hits):
        if group and ts - group[-1][0] > gap_seconds:
            flush()
            group = []
        group.append((ts, conf))
    if group:
        flush()
    return events


def _open_writer(path_stem: Path, fps: float, size: tuple[int, int]) -> tuple[Any, Path, str]:
    """Open a VideoWriter, preferring codecs that browsers can play."""
    import cv2

    candidates = [
        ("avc1", ".mp4", "video/mp4"),  # H.264: plays everywhere, if the OpenCV build has it
        ("VP80", ".webm", "video/webm"),  # VP8: plays in Chrome/Firefox/Edge
        ("mp4v", ".mp4", "video/mp4"),  # last resort: may need transcoding to play in a browser
    ]
    for fourcc, ext, mime in candidates:
        out_path = path_stem.with_suffix(ext)
        writer = cv2.VideoWriter(str(out_path), cv2.VideoWriter.fourcc(*fourcc), fps, size)
        if writer.isOpened():
            return writer, out_path, mime
        writer.release()
    raise VideoProcessingError("Could not create the annotated output video.")


def _annotate(frame: Any, detections: list[Detection], threshold: float, ts: float) -> None:
    import cv2

    for det in detections:
        if det.confidence < threshold:
            continue
        x1, y1, x2, y2 = (int(v) for v in det.box)
        cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 255), 2)
        label = f"{det.class_name} {det.confidence:.2f}"
        cv2.putText(
            frame, label, (x1, max(y1 - 8, 16)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2
        )
    minutes, seconds = divmod(ts, 60)
    cv2.putText(
        frame,
        f"{int(minutes):02d}:{seconds:05.2f}",
        (10, 28),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (255, 255, 255),
        2,
    )


@dataclass
class _FrameScan:
    """Mutable state of one pass over a video: inference, hit collection, optional annotation."""

    model: AccidentModel
    params: DetectionParams
    fps: float
    stride: int
    annotated_stem: Path | None
    hits: list[tuple[float, float]] = field(default_factory=list)
    max_conf: float = 0.0
    analyzed: int = 0
    writer: Any = None
    annotated_path: Path | None = None
    annotated_mime: str | None = None

    def process(self, frame_index: int, frame: Any) -> None:
        timestamp = frame_index / self.fps
        try:
            detections = self.model.detect_accidents(frame, REPORT_FLOOR_CONFIDENCE)
        except Exception as err:
            logger.exception("accident_inference_failed", frame_index=frame_index)
            raise InferenceError("The AI model failed while analysing the video.") from err
        self.analyzed += 1

        frame_conf = max((d.confidence for d in detections), default=0.0)
        self.max_conf = max(self.max_conf, frame_conf)
        if frame_conf >= self.params.confidence_threshold:
            self.hits.append((timestamp, frame_conf))

        if self.annotated_stem is not None:
            if self.writer is None:
                height, width = frame.shape[:2]
                self.writer, self.annotated_path, self.annotated_mime = _open_writer(
                    self.annotated_stem, self.fps / self.stride, (width, height)
                )
            _annotate(frame, detections, self.params.confidence_threshold, timestamp)
            self.writer.write(frame)

    def release(self) -> None:
        if self.writer is not None:
            self.writer.release()
            self.writer = None


def _read_fps(capture: Any, warnings: list[str]) -> float:
    import cv2

    fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
    if not math.isfinite(fps) or fps <= 0 or fps > 1000:
        warnings.append(f"Video reports an invalid frame rate; assuming {FALLBACK_FPS:g} fps.")
        return FALLBACK_FPS
    return fps


def analyze_video(
    video_path: Path,
    model: AccidentModel,
    params: DetectionParams,
    *,
    annotated_stem: Path | None = None,
    progress: Callable[[float], None] | None = None,
) -> AnalysisResult:
    """Run the accident model over sampled frames of a local video file."""
    import cv2

    capture = cv2.VideoCapture(str(video_path))
    scan: _FrameScan | None = None
    warnings: list[str] = []
    try:
        if not capture.isOpened():
            raise UnreadableVideoError("The video file is corrupted or in an unsupported format.")

        fps = _read_fps(capture, warnings)
        total_frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        stride = max(1, round(fps / params.sample_fps))
        scan = _FrameScan(model, params, fps, stride, annotated_stem)
        frame_index = -1
        last_reported = 0.0

        # grab() advances without a full decode; only sampled frames are retrieved (decoded).
        while capture.grab():
            frame_index += 1
            if frame_index % stride:
                continue
            ok, frame = capture.retrieve()
            if not ok or frame is None:
                warnings.append(f"Frame {frame_index} could not be decoded and was skipped.")
                continue
            scan.process(frame_index, frame)

            if progress and total_frames > 0:
                fraction = min(frame_index / total_frames, 1.0)
                if fraction - last_reported >= 0.05:
                    last_reported = fraction
                    progress(fraction)

        if scan.analyzed == 0:
            raise UnreadableVideoError("No frames could be read; the video may be corrupted.")
        if total_frames > 0 and frame_index + 1 < total_frames * 0.9:
            warnings.append(
                f"Decoding stopped at frame {frame_index + 1} of {total_frames}; "
                "the end of the video may be damaged."
            )

        events = group_events(
            scan.hits, gap_seconds=params.event_gap_seconds, min_hits=params.min_hits
        )
        confidence = max((e.peak_confidence for e in events), default=round(scan.max_conf, 4))
        return AnalysisResult(
            accident_detected=bool(events),
            confidence_score=confidence,
            events=events,
            duration_seconds=round((frame_index + 1) / fps, 3),
            video_fps=round(fps, 3),
            frames_analyzed=scan.analyzed,
            frame_stride=stride,
            max_frame_confidence=round(scan.max_conf, 4),
            annotated_video_path=scan.annotated_path,
            annotated_content_type=scan.annotated_mime,
            warnings=warnings,
        )
    finally:
        capture.release()
        if scan is not None:
            scan.release()
