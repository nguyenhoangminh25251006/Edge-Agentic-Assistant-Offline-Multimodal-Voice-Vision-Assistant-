"""stub.py — Model-free detector backend for pipeline bring-up and testing."""

from __future__ import annotations

import time

import numpy as np

from cv_node.contracts import Detection, FrameOutcome, InferenceResult


class StubDetector:
    """Runnable placeholder detector used before real YOLO weights are deployed.

    By default returns ``NO_MODULE`` with no detections. Can be configured with
    a fixed outcome or callback for end-to-end pipeline verification.
    """

    def __init__(
        self,
        *,
        model_id: str = "stub-v0",
        default_outcome: FrameOutcome = FrameOutcome.NO_MODULE,
        fixed_detections: list[Detection] | None = None,
    ) -> None:
        self._model_id = model_id
        self._default_outcome = default_outcome
        self._fixed_detections = list(fixed_detections or [])

    @property
    def model_id(self) -> str:
        return self._model_id

    def detect(self, frame_bgr: np.ndarray) -> InferenceResult:
        t0 = time.perf_counter()
        h = int(frame_bgr.shape[0]) if frame_bgr is not None and frame_bgr.ndim >= 2 else 480
        dets = list(self._fixed_detections)
        center_y = dets[0].center_y_norm * h if dets else None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return InferenceResult(
            detections=dets,
            outcome=self._default_outcome,
            inference_ms=elapsed_ms,
            target_center_y_px=center_y,
            model_id=self._model_id,
        )
