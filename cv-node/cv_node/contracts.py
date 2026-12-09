"""contracts.py — Model & detector abstraction for zero-hassle model drop-in.

To plug in a trained YOLO (or custom) model:
1. Implement ``DetectorBackend`` (single ``detect(frame_bgr)`` method), OR
2. Point ``EAA_CV_MODEL_MANIFEST`` at a ``model_manifest.yaml`` using the
   built-in ``onnx_yolo`` or ``ultralytics_yolo`` backend.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

import numpy as np


class FrameOutcome(StrEnum):
    """Mutually exclusive per-frame classification buckets (§3 / §5.2)."""

    ON = "on"
    OFF = "off"
    UNSURE = "unsure"
    NO_MODULE = "no_module"


@dataclass(frozen=True, slots=True)
class Detection:
    """Single normalized object detection.

    ``bbox`` MUST be normalized ``[x, y, w, h]`` in ``[0.0, 1.0]`` (top-left x/y,
    width, height) matching ``SlotResult.bbox`` and HMI percentage overlays.
    """

    label: str
    confidence: float
    bbox: tuple[float, float, float, float]  # [x, y, w, h] normalized [0.0, 1.0]
    class_id: int = 0
    outcome_hint: FrameOutcome | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def center_y_norm(self) -> float:
        return self.bbox[1] + 0.5 * self.bbox[3]


@dataclass(frozen=True, slots=True)
class InferenceResult:
    """Output of running a detector on one frame."""

    detections: list[Detection]
    outcome: FrameOutcome
    inference_ms: float
    target_center_y_px: float | None = None
    model_id: str = "stub"


@runtime_checkable
class DetectorBackend(Protocol):
    """Pluggable inference backend contract."""

    @property
    def model_id(self) -> str: ...

    def detect(self, frame_bgr: np.ndarray) -> InferenceResult:
        """Run inference on a BGR uint8 image (H, W, 3) and return normalized detections."""
        ...
