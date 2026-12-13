"""Accident processor: event grouping, frame sampling and corrupted-input handling.

A stub stands in for the YOLO model so these tests need no weights; it is test-only and keyed on
the synthetic frames' content, never used by the application.
"""

from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from app.modules.detection.model import Detection
from app.modules.detection.processor import (
    DetectionParams,
    UnreadableVideoError,
    analyze_video,
    group_events,
)

PARAMS = DetectionParams(confidence_threshold=0.5, sample_fps=5, event_gap_seconds=1.0, min_hits=2)


class BrightFrameStub:
    """Reports an 'accident' on frames whose mean brightness is high (test fixture only)."""

    def __init__(self) -> None:
        self.calls = 0

    def detect_accidents(self, frame: Any, min_confidence: float) -> list[Detection]:
        self.calls += 1
        if float(frame.mean()) > 128:
            return [Detection("accident", 0.9, (1.0, 1.0, 10.0, 10.0))]
        return []


def _write_video(path: Path, fps: int, bright: list[bool]) -> None:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (64, 48))
    assert writer.isOpened()
    for is_bright in bright:
        writer.write(np.full((48, 64, 3), 255 if is_bright else 0, dtype=np.uint8))
    writer.release()


class TestGroupEvents:
    def test_merges_close_hits_and_drops_isolated_ones(self) -> None:
        hits = [(1.0, 0.6), (1.2, 0.8), (1.4, 0.7), (5.0, 0.99), (9.0, 0.55), (9.8, 0.65)]
        events = group_events(hits, gap_seconds=1.0, min_hits=2)
        assert [(e.start_seconds, e.end_seconds, e.hit_count) for e in events] == [
            (1.0, 1.4, 3),
            (9.0, 9.8, 2),
        ]
        assert events[0].peak_confidence == 0.8
        assert events[0].peak_seconds == 1.2

    def test_no_hits(self) -> None:
        assert group_events([], gap_seconds=1.0, min_hits=1) == []


class TestAnalyzeVideo:
    def test_detects_accident_window_with_sampling(self, tmp_path: Path) -> None:
        video = tmp_path / "clip.mp4"
        # 10 s at 25 fps; bright (= "accident") between 4 s and 6 s.
        _write_video(video, 25, [100 <= i < 150 for i in range(250)])
        stub = BrightFrameStub()

        result = analyze_video(video, stub, PARAMS)  # type: ignore[arg-type]

        assert result.frame_stride == 5  # 25 fps / 5 samples per second
        assert stub.calls == result.frames_analyzed == 50
        assert result.accident_detected is True
        assert len(result.events) == 1
        event = result.events[0]
        assert 3.9 <= event.start_seconds <= 4.2
        assert 5.6 <= event.end_seconds <= 6.0
        assert result.confidence_score == 0.9

    def test_no_accident(self, tmp_path: Path) -> None:
        video = tmp_path / "calm.mp4"
        _write_video(video, 25, [False] * 100)
        result = analyze_video(video, BrightFrameStub(), PARAMS)  # type: ignore[arg-type]
        assert result.accident_detected is False
        assert result.events == []
        assert result.confidence_score == 0.0

    def test_corrupted_file_is_rejected(self, tmp_path: Path) -> None:
        bogus = tmp_path / "broken.mp4"
        bogus.write_bytes(b"this is not a video" * 100)
        with pytest.raises(UnreadableVideoError):
            analyze_video(bogus, BrightFrameStub(), PARAMS)  # type: ignore[arg-type]

    def test_annotated_output_written(self, tmp_path: Path) -> None:
        video = tmp_path / "clip.mp4"
        _write_video(video, 10, [i % 2 == 0 for i in range(30)])
        result = analyze_video(
            video,
            BrightFrameStub(),  # type: ignore[arg-type]
            PARAMS,
            annotated_stem=tmp_path / "annotated",
        )
        assert result.annotated_video_path is not None
        assert result.annotated_video_path.stat().st_size > 0
