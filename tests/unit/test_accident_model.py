"""Counter-evidence: a more confident overlapping 'Non Accident' box vetoes an accident box."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.detection.model import AccidentModel


class _Tensor(list):  # stands in for a torch tensor: only .tolist() and len() are used
    def tolist(self) -> list[Any]:
        return list(self)


class _Boxes(SimpleNamespace):
    def __len__(self) -> int:
        return len(self.cls)


class _FakeYolo:
    def __init__(self, boxes: list[tuple[int, float, tuple[float, float, float, float]]]):
        self.boxes = boxes

    def predict(self, frame: Any, **kwargs: Any) -> list[Any]:
        cls, conf, xyxy = zip(*self.boxes, strict=True) if self.boxes else ((), (), ())
        boxes = _Boxes(cls=_Tensor(cls), conf=_Tensor(conf), xyxy=_Tensor(xyxy))
        return [SimpleNamespace(boxes=boxes)]


def _model(boxes: list[tuple[int, float, tuple[float, float, float, float]]]) -> AccidentModel:
    return AccidentModel(
        model=_FakeYolo(boxes),
        weights_path=Path("fake.pt"),
        accident_class_ids=frozenset({0}),
        class_names={0: "Accident", 1: "Non Accident"},
        image_size=640,
        device="",
        non_accident_class_ids=frozenset({1}),
    )


BOX = (0.0, 0.0, 100.0, 100.0)
FAR = (500.0, 500.0, 600.0, 600.0)


@pytest.mark.parametrize(
    ("boxes", "kept"),
    [
        ([(0, 0.8, BOX)], 1),  # no counter-evidence
        ([(0, 0.8, BOX), (1, 0.9, BOX)], 0),  # overlapping, more confident non-accident: vetoed
        ([(0, 0.8, BOX), (1, 0.6, BOX)], 1),  # non-accident less confident: kept
        ([(0, 0.8, BOX), (1, 0.9, FAR)], 1),  # non-accident elsewhere in the frame: kept
        ([(1, 0.9, BOX)], 0),  # non-accident boxes are never returned
    ],
)
def test_non_accident_veto(boxes: list[Any], kept: int) -> None:
    assert len(_model(boxes).detect_accidents(object(), 0.05)) == kept
