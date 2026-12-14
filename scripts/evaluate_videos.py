"""Run the accident detector over test videos exactly as the API does, and print the verdicts.

Use it after (re)training to check real footage, not just the dataset's mAP:
    python scripts/evaluate_videos.py "example videos"
    python scripts/evaluate_videos.py clip1.mp4 clip2.mp4 --threshold 0.75
    python scripts/evaluate_videos.py "example videos" --weights models/new_accident_yolo.pt

Settings (threshold, sample fps, min hits...) come from .env unless overridden here.
"""

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

VIDEO_SUFFIXES = {".mp4", ".avi", ".mov", ".mkv", ".webm"}


def collect_videos(paths: list[Path]) -> list[Path]:
    videos: list[Path] = []
    for path in paths:
        if path.is_dir():
            videos.extend(sorted(p for p in path.iterdir() if p.suffix.lower() in VIDEO_SUFFIXES))
        elif path.is_file():
            videos.append(path)
        else:
            sys.exit(f"Not found: {path}")
    if not videos:
        sys.exit("No videos found")
    return videos


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("paths", nargs="+", type=Path, help="Video files or folders of videos")
    p.add_argument("--weights", help="Weights to test (default: ACCIDENT_MODEL_PATH from .env)")
    p.add_argument("--threshold", type=float, help="Override ACCIDENT_CONF_THRESHOLD")
    args = p.parse_args()

    # Overrides must be in the environment before the settings are first read.
    if args.weights:
        os.environ["ACCIDENT_MODEL_PATH"] = args.weights
    if args.threshold is not None:
        os.environ["ACCIDENT_CONF_THRESHOLD"] = str(args.threshold)

    from app.core.config import get_settings
    from app.modules.detection.model import build_accident_model
    from app.modules.detection.processor import DetectionParams, analyze_video

    settings = get_settings()
    model = build_accident_model(settings)
    params = DetectionParams(
        confidence_threshold=settings.ACCIDENT_CONF_THRESHOLD,
        sample_fps=settings.DETECTION_SAMPLE_FPS,
        event_gap_seconds=settings.DETECTION_EVENT_GAP_SECONDS,
        min_hits=settings.DETECTION_MIN_HITS,
    )
    print(
        f"Model: {model.weights_path}\nThreshold: {params.confidence_threshold}  "
        f"sample fps: {params.sample_fps}  min hits: {params.min_hits}\n"
    )

    for video in collect_videos(args.paths):
        result = analyze_video(video, model, params)
        verdict = "ACCIDENT" if result.accident_detected else "no accident"
        print(f"{verdict:12}  peak score {result.max_frame_confidence:.2f}  {video.name}")
        for event in result.events:
            print(
                f"{'':14}event {event.start_seconds:.1f}s-{event.end_seconds:.1f}s, "
                f"{event.hit_count} frames, peak {event.peak_confidence:.2f}"
            )


if __name__ == "__main__":
    main()
