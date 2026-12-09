"""manifest.py — Declarative YOLO model manifest loader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from cv_node.contracts import DetectorBackend, FrameOutcome
from cv_node.inference.stub import StubDetector
from cv_node.inference.yolo_onnx import OnnxYoloDetector, UltralyticsYoloDetector


class ModelManifest(BaseModel):
    """Schema for ``model_manifest.yaml`` / ``model_manifest.json``."""

    model_config = ConfigDict(extra="forbid")

    model_id: str = Field(min_length=1)
    backend: Literal["stub", "onnx_yolo", "ultralytics_yolo"] = "stub"
    weights_path: str | None = None
    input_size: tuple[int, int] = (640, 640)
    conf_threshold: float = Field(default=0.25, ge=0.0, le=1.0)
    iou_threshold: float = Field(default=0.45, gt=0.0, le=1.0)
    class_names: list[str] = Field(default_factory=lambda: ["on", "off", "unsure"])
    class_outcomes: dict[str, FrameOutcome] = Field(
        default_factory=lambda: {
            "on": FrameOutcome.ON,
            "off": FrameOutcome.OFF,
            "unsure": FrameOutcome.UNSURE,
        }
    )

    @classmethod
    def from_file(cls, path: Path) -> ModelManifest:
        raw_text = path.read_text(encoding="utf-8")
        data: dict[str, Any]
        if path.suffix.lower() == ".json":
            data = json.loads(raw_text)
        else:
            data = yaml.safe_load(raw_text) or {}
        return cls.model_validate(data)


def load_detector_from_manifest(manifest_path: Path | None) -> DetectorBackend:
    """Instantiate a ``DetectorBackend`` from a manifest file, or ``StubDetector`` if None."""
    if manifest_path is None:
        return StubDetector()

    manifest = ModelManifest.from_file(manifest_path)
    if manifest.backend == "stub":
        return StubDetector(model_id=manifest.model_id)

    if not manifest.weights_path:
        raise ValueError(f"Manifest backend {manifest.backend!r} requires weights_path")

    weights = Path(manifest.weights_path)
    if not weights.is_absolute():
        weights = (manifest_path.parent / weights).resolve()

    if manifest.backend == "onnx_yolo":
        return OnnxYoloDetector(
            model_id=manifest.model_id,
            weights_path=weights,
            input_size=manifest.input_size,
            conf_threshold=manifest.conf_threshold,
            iou_threshold=manifest.iou_threshold,
            class_names=manifest.class_names,
            class_outcomes=manifest.class_outcomes,
        )

    if manifest.backend == "ultralytics_yolo":
        return UltralyticsYoloDetector(
            model_id=manifest.model_id,
            weights_path=weights,
            conf_threshold=manifest.conf_threshold,
            iou_threshold=manifest.iou_threshold,
            class_outcomes=manifest.class_outcomes,
        )

    raise ValueError(f"Unsupported detector backend: {manifest.backend!r}")
