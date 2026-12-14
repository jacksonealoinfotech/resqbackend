"""Accident-detection model: loaded once per process at startup, shared by all detection jobs.

The weights must be a YOLO checkpoint trained on an accident dataset (scripts/train_accident_model.py).
Loading is refused when none of the checkpoint's class names matches ACCIDENT_CLASS_NAMES, so a
generic COCO checkpoint (car, person, ...) can never be mistaken for an accident detector.
"""

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import ApplicationError
from app.core.logging import get_logger

logger = get_logger("accident_model")


class ModelUnavailableError(ApplicationError):
    """The accident model is not loaded (weights missing or invalid)."""

    def __init__(self) -> None:
        super().__init__(
            message=(
                "Accident detection model is not available on the server. "
                "An administrator must install trained weights (see server logs)."
            ),
            error_code=ErrorCode.MODEL_UNAVAILABLE,
            status_code=503,
        )


# An accident box is vetoed by a "non accident" box covering the same region (IoU at least this)
# with a higher confidence: the model is then more sure the scene is normal.
VETO_IOU = 0.5


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1, iy1, ix2, iy2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


class ModelConfigurationError(Exception):
    """The weights file exists but cannot be used as an accident detector."""


@dataclass(frozen=True)
class Detection:
    class_name: str
    confidence: float
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 in pixels


@dataclass
class AccidentModel:
    """Thread-safe wrapper around an Ultralytics YOLO model."""

    model: Any
    weights_path: Path
    accident_class_ids: frozenset[int]
    class_names: dict[int, str]
    image_size: int
    device: str
    model_card: dict[str, Any] | None = None
    non_accident_class_ids: frozenset[int] = frozenset()
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def name(self) -> str:
        return self.weights_path.name

    def detect_accidents(self, frame: Any, min_confidence: float) -> list[Detection]:
        """Run inference on one BGR frame and return accident-class boxes only.

        Accident boxes overlapping a more confident non-accident box are dropped (counter-evidence).
        Ultralytics predictors keep per-call state, so calls are serialized with a lock.
        """
        kwargs: dict[str, Any] = {
            "conf": min_confidence,
            "imgsz": self.image_size,
            "verbose": False,
        }
        if self.device:
            kwargs["device"] = self.device
        with self._lock:
            results = self.model.predict(frame, **kwargs)
        detections: list[Detection] = []
        vetoes: list[tuple[float, tuple[float, float, float, float]]] = []
        for result in results:
            boxes = result.boxes
            if boxes is None or len(boxes) == 0:
                continue
            for cls_id, conf, xyxy in zip(
                boxes.cls.tolist(), boxes.conf.tolist(), boxes.xyxy.tolist(), strict=True
            ):
                class_id = int(cls_id)
                x1, y1, x2, y2 = (float(v) for v in xyxy)
                if class_id in self.accident_class_ids:
                    detections.append(
                        Detection(self.class_names[class_id], float(conf), (x1, y1, x2, y2))
                    )
                elif class_id in self.non_accident_class_ids:
                    vetoes.append((float(conf), (x1, y1, x2, y2)))
        if not vetoes:
            return detections
        return [
            d
            for d in detections
            if not any(c > d.confidence and _iou(d.box, box) >= VETO_IOU for c, box in vetoes)
        ]


def _load_model_card(weights_path: Path) -> dict[str, Any] | None:
    """Read the provenance file written by the training script (<weights>.json), if present."""
    card_path = weights_path.with_suffix(".json")
    if not card_path.is_file():
        return None
    try:
        card: dict[str, Any] = json.loads(card_path.read_text(encoding="utf-8"))
        return card
    except (OSError, ValueError):
        logger.warning("accident_model_card_unreadable", path=str(card_path))
        return None


def build_accident_model(settings: Settings) -> AccidentModel:
    """Load weights from disk and validate that they contain an accident class."""
    weights_path = Path(settings.ACCIDENT_MODEL_PATH).expanduser().resolve()
    if not weights_path.is_file():
        raise FileNotFoundError(f"weights file not found at {weights_path}")

    try:
        from ultralytics import YOLO  # type: ignore[attr-defined]
    except ImportError as err:  # pragma: no cover - depends on installation
        raise ModelConfigurationError(
            "the 'ultralytics' package is not installed (pip install -r requirements.txt)"
        ) from err

    model = YOLO(str(weights_path))
    if getattr(model, "task", "detect") != "detect":
        raise ModelConfigurationError(
            f"expected an object-detection checkpoint, got task '{model.task}'"
        )
    class_names = {int(k): str(v) for k, v in dict(model.names).items()}
    wanted = settings.accident_class_names
    accident_ids = frozenset(i for i, n in class_names.items() if n.lower() in wanted)
    if not accident_ids:
        raise ModelConfigurationError(
            f"none of the model classes {sorted(class_names.values())} matches "
            f"ACCIDENT_CLASS_NAMES={sorted(wanted)}. A generic YOLO checkpoint cannot detect "
            "accidents; train one with scripts/train_accident_model.py."
        )
    unwanted = settings.non_accident_class_names
    non_accident_ids = frozenset(
        i for i, n in class_names.items() if n.lower() in unwanted and i not in accident_ids
    )
    return AccidentModel(
        model=model,
        non_accident_class_ids=non_accident_ids,
        weights_path=weights_path,
        accident_class_ids=accident_ids,
        class_names=class_names,
        image_size=settings.DETECTION_IMAGE_SIZE,
        device=settings.DETECTION_DEVICE.strip(),
        model_card=_load_model_card(weights_path),
    )


_model: AccidentModel | None = None
_load_error: str | None = "model has not been loaded yet"


def load_accident_model(settings: Settings | None = None) -> AccidentModel | None:
    """Load the process-wide model (called once from the application lifespan).

    Never raises: the API keeps serving and detection endpoints answer 503 with the reason.
    """
    global _model, _load_error
    settings = settings or get_settings()
    try:
        model = build_accident_model(settings)
    except Exception as err:
        _model = None
        _load_error = str(err)
        logger.error("accident_model_unavailable", reason=_load_error)
        return None
    _model, _load_error = model, None
    # Logged outside the try: a logging problem must never discard a successfully loaded model.
    logger.info(
        "accident_model_loaded",
        weights=str(model.weights_path),
        classes=sorted(model.class_names.values()),
        accident_classes=sorted(model.class_names[i] for i in model.accident_class_ids),
        non_accident_classes=sorted(model.class_names[i] for i in model.non_accident_class_ids),
        device=model.device or "auto",
        source=(model.model_card or {}).get("dataset"),
    )
    return model


def get_accident_model() -> AccidentModel:
    """Return the loaded model or raise a 503 explaining why it is unavailable."""
    if _model is None:
        logger.warning("accident_model_requested_but_unavailable", reason=_load_error)
        raise ModelUnavailableError()
    return _model


def model_status() -> dict[str, Any]:
    """Health of the accident model for the admin dashboard (never raises)."""
    settings = get_settings()
    if _model is None:
        return {
            "available": False,
            "reason": _load_error,
            "confidence_threshold": settings.ACCIDENT_CONF_THRESHOLD,
            "sample_fps": settings.DETECTION_SAMPLE_FPS,
        }
    card = _model.model_card or {}
    return {
        "available": True,
        "reason": None,
        "name": _model.name,
        "classes": sorted(_model.class_names.values()),
        "accident_classes": sorted(_model.class_names[i] for i in _model.accident_class_ids),
        "dataset": card.get("dataset"),
        "base_model": card.get("base_model"),
        "trained_at": card.get("trained_at"),
        "validation_metrics": card.get("metrics_val"),
        "device": _model.device or "auto",
        "confidence_threshold": settings.ACCIDENT_CONF_THRESHOLD,
        "sample_fps": settings.DETECTION_SAMPLE_FPS,
    }
