"""Fine-tune a YOLO detector on a road-accident dataset and install it for the API.

Pretrained COCO YOLO weights know "car", "truck", "person"... but have no notion of an accident,
so they are only the *starting point* here (transfer learning). The resulting checkpoint is copied
to ACCIDENT_MODEL_PATH together with a JSON "model card" recording where it came from.

Dataset options
  A) Roboflow Universe (export in YOLO format; needs a free API key):
       export ROBOFLOW_API_KEY=...            # never commit it
       python scripts/train_accident_model.py \
           --roboflow-workspace <workspace> --roboflow-project <project> --roboflow-version <n>
  B) Any dataset already in Ultralytics YOLO format:
       python scripts/train_accident_model.py --data path/to/data.yaml --dataset-source "<url>"

Reducing false alarms
  A detector trained only on crash photos learns "close-up car = accident". Add many frames of
  normal traffic (dashcam/CCTV, no accident) as background images; they get empty label files:
       python scripts/train_accident_model.py ... --background-dir path/to/normal_traffic_frames

Requires: pip install -r requirements-train.txt   (a GPU, e.g. Google Colab, is strongly advised)
"""

import argparse
import json
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    src = p.add_argument_group("dataset")
    src.add_argument("--data", type=Path, help="Existing YOLO data.yaml (option B)")
    src.add_argument("--dataset-source", help="Where the --data dataset came from (for the card)")
    src.add_argument("--roboflow-workspace")
    src.add_argument("--roboflow-project")
    src.add_argument("--roboflow-version", type=int)
    train = p.add_argument_group("training")
    src.add_argument(
        "--background-dir",
        type=Path,
        help="Folder of normal-traffic images (no accident) added to the training split as negatives",
    )
    train.add_argument("--base-model", default="yolo11s.pt", help="COCO checkpoint to fine-tune")
    train.add_argument("--epochs", type=int, default=100)
    train.add_argument("--imgsz", type=int, default=640)
    train.add_argument("--batch", type=int, default=16)
    train.add_argument("--patience", type=int, default=25, help="Early-stopping patience")
    train.add_argument("--device", default=None, help="cpu | mps | 0 (CUDA). Default: auto")
    p.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "models" / "accident_yolo.pt",
        help="Where the API loads weights from (ACCIDENT_MODEL_PATH)",
    )
    args = p.parse_args()
    use_roboflow = any([args.roboflow_workspace, args.roboflow_project, args.roboflow_version])
    if bool(args.data) == use_roboflow:
        p.error("give either --data or the three --roboflow-* options")
    if use_roboflow and not all(
        [args.roboflow_workspace, args.roboflow_project, args.roboflow_version]
    ):
        p.error("--roboflow-workspace, --roboflow-project and --roboflow-version are all required")
    return args


def download_roboflow(workspace: str, project: str, version: int) -> tuple[Path, str]:
    api_key = os.environ.get("ROBOFLOW_API_KEY")
    if not api_key:
        sys.exit("Set ROBOFLOW_API_KEY (https://app.roboflow.com/settings/api).")
    try:
        from roboflow import Roboflow
    except ImportError:
        sys.exit("Install training extras first: pip install -r requirements-train.txt")

    location = REPO_ROOT / "datasets" / f"{workspace}-{project}-v{version}"
    dataset = (
        Roboflow(api_key=api_key)
        .workspace(workspace)
        .project(project)
        .version(version)
        .download("yolov8", location=str(location))
    )
    source = f"https://universe.roboflow.com/{workspace}/{project}/dataset/{version}"
    return Path(dataset.location) / "data.yaml", source


def normalize_data_yaml(data_yaml: Path) -> Path:
    """Rewrite split paths as absolute ones (Roboflow exports use '../train/images')."""
    root = data_yaml.parent.resolve()
    config: dict[str, Any] = yaml.safe_load(data_yaml.read_text(encoding="utf-8"))
    for split, folder in (("train", "train"), ("val", "valid"), ("test", "test")):
        candidate = root / folder / "images"
        if candidate.is_dir():
            config[split] = str(candidate)
    config.pop("path", None)
    if "val" not in config:
        sys.exit(f"{data_yaml} has no validation split; one is required to measure accuracy.")
    fixed = root / "data.resolved.yaml"
    fixed.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return fixed


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def add_background_images(data_yaml: Path, background_dir: Path) -> int:
    """Copy negative images into the training split with empty label files (YOLO background)."""
    config: dict[str, Any] = yaml.safe_load(data_yaml.read_text(encoding="utf-8"))
    train_images = Path(config["train"])
    train_labels = train_images.parent / "labels"
    if not background_dir.is_dir():
        sys.exit(f"--background-dir {background_dir} is not a folder")
    train_labels.mkdir(parents=True, exist_ok=True)
    added = 0
    for image in sorted(background_dir.rglob("*")):
        if image.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        target = train_images / f"bg_{added:06d}{image.suffix.lower()}"
        shutil.copy2(image, target)
        (train_labels / f"{target.stem}.txt").write_text("", encoding="utf-8")
        added += 1
    if added == 0:
        sys.exit(f"No images found in {background_dir}")
    return added


def main() -> None:
    args = parse_args()
    from ultralytics import YOLO
    from ultralytics import __version__ as ultralytics_version

    if args.data:
        data_yaml, source = args.data.resolve(), args.dataset_source or str(args.data.resolve())
    else:
        data_yaml, source = download_roboflow(
            args.roboflow_workspace, args.roboflow_project, args.roboflow_version
        )
    data_yaml = normalize_data_yaml(data_yaml)
    names = yaml.safe_load(data_yaml.read_text(encoding="utf-8")).get("names")
    print(f"Dataset: {source}\nClasses: {names}")
    backgrounds = 0
    if args.background_dir:
        backgrounds = add_background_images(data_yaml, args.background_dir.resolve())
        print(f"Added {backgrounds} background (no accident) images to the training split")

    model = YOLO(args.base_model)
    train_kwargs: dict[str, Any] = {
        "data": str(data_yaml),
        "epochs": args.epochs,
        "imgsz": args.imgsz,
        "batch": args.batch,
        "patience": args.patience,
        "project": str(REPO_ROOT / "runs" / "accident"),
        "name": datetime.now(UTC).strftime("%Y%m%d-%H%M%S"),
    }
    if args.device:
        train_kwargs["device"] = args.device
    model.train(**train_kwargs)

    best = Path(model.trainer.best)
    if not best.is_file():
        sys.exit("Training finished without producing best.pt")
    trained = YOLO(str(best))
    metrics = trained.val(data=str(data_yaml), imgsz=args.imgsz, split="val", verbose=False)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(best, args.output)
    card = {
        "weights": args.output.name,
        "task": "detect",
        "classes": {int(k): v for k, v in trained.names.items()},
        "dataset": source,
        "base_model": args.base_model,
        "epochs_requested": args.epochs,
        "background_images": backgrounds,
        "imgsz": args.imgsz,
        "metrics_val": {
            "mAP50": round(float(metrics.box.map50), 4),
            "mAP50-95": round(float(metrics.box.map), 4),
            "precision": round(float(metrics.box.mp), 4),
            "recall": round(float(metrics.box.mr), 4),
        },
        "trained_at": datetime.now(UTC).isoformat(),
        "ultralytics_version": ultralytics_version,
        "training_run": str(best.parent.parent),
    }
    args.output.with_suffix(".json").write_text(json.dumps(card, indent=2), encoding="utf-8")

    print(f"\nInstalled weights: {args.output}\nModel card: {args.output.with_suffix('.json')}")
    print(f"Validation metrics: {card['metrics_val']}")
    print(
        "Set ACCIDENT_CLASS_NAMES in .env to the accident class name(s) above "
        f"(available: {sorted(card['classes'].values())}), then restart the API."
    )


if __name__ == "__main__":
    main()
