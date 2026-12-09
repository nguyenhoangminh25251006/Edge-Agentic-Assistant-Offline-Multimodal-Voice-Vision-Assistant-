"""yolo_onnx.py — Ready-to-deploy YOLO backends (OpenCV DNN ONNX + optional Ultralytics)."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from cv_node.contracts import Detection, FrameOutcome, InferenceResult
from cv_node.nms import apply_nms


def _resolve_outcome(
    detections: list[Detection],
    class_outcomes: dict[str, FrameOutcome],
) -> tuple[FrameOutcome, float | None]:
    """Derive a single frame's tri-state outcome from its kept detections."""
    if not detections:
        return FrameOutcome.NO_MODULE, None

    outcomes = [
        det.outcome_hint or class_outcomes.get(det.label, FrameOutcome.UNSURE)
        for det in detections
    ]
    if FrameOutcome.OFF in outcomes:
        chosen = FrameOutcome.OFF
    elif FrameOutcome.UNSURE in outcomes:
        chosen = FrameOutcome.UNSURE
    elif FrameOutcome.ON in outcomes:
        chosen = FrameOutcome.ON
    else:
        chosen = FrameOutcome.NO_MODULE

    # Primary target center Y (normalized) is taken from the highest-confidence detection
    best = max(detections, key=lambda d: d.confidence)
    return chosen, best.center_y_norm


class OnnxYoloDetector:
    """OpenCV DNN ONNX YOLO detector (zero torch/ultralytics dependency)."""

    def __init__(
        self,
        *,
        model_id: str,
        weights_path: Path,
        input_size: tuple[int, int] = (640, 640),
        conf_threshold: float = 0.25,
        iou_threshold: float = 0.45,
        class_names: list[str] | None = None,
        class_outcomes: dict[str, FrameOutcome] | None = None,
    ) -> None:
        if not weights_path.exists():
            raise FileNotFoundError(f"ONNX weights not found: {weights_path}")
        import cv2

        self._cv2 = cv2
        self._model_id = model_id
        self._net = cv2.dnn.readNetFromONNX(str(weights_path))
        self._input_size = input_size
        self._conf_threshold = conf_threshold
        self._iou_threshold = iou_threshold
        self._class_names = class_names or ["on", "off", "unsure"]
        self._class_outcomes = class_outcomes or {
            "on": FrameOutcome.ON,
            "off": FrameOutcome.OFF,
            "unsure": FrameOutcome.UNSURE,
        }

    @property
    def model_id(self) -> str:
        return self._model_id

    def detect(self, frame_bgr: np.ndarray) -> InferenceResult:
        t0 = time.perf_counter()
        h, w = frame_bgr.shape[:2]
        in_w, in_h = self._input_size
        blob = self._cv2.dnn.blobFromImage(frame_bgr, 1.0 / 255.0, (in_w, in_h), swapRB=True, crop=False)
        self._net.setInput(blob)
        raw = self._net.forward()

        # Support standard YOLOv8/v11 [1, 4+C, N] or [1, N, 4+C] output
        preds = np.squeeze(raw)
        if preds.ndim == 2 and preds.shape[0] < preds.shape[1] and preds.shape[0] <= 128:
            preds = preds.T

        raw_dets: list[Detection] = []
        if preds.ndim == 2 and preds.shape[1] >= 5:
            boxes = preds[:, :4]
            scores_mat = preds[:, 4:]
            class_ids = np.argmax(scores_mat, axis=1)
            confs = scores_mat[np.arange(len(preds)), class_ids]

            mask = confs >= self._conf_threshold
            for box, cid, conf in zip(boxes[mask], class_ids[mask], confs[mask]):
                cx, cy, bw, bh = (float(v) for v in box)
                x_norm = (cx - 0.5 * bw) / in_w
                y_norm = (cy - 0.5 * bh) / in_h
                w_norm = bw / in_w
                h_norm = bh / in_h
                cid_int = int(cid)
                label = (
                    self._class_names[cid_int]
                    if 0 <= cid_int < len(self._class_names)
                    else f"class_{cid_int}"
                )
                raw_dets.append(
                    Detection(
                        label=label,
                        confidence=float(conf),
                        bbox=(x_norm, y_norm, w_norm, h_norm),
                        class_id=cid_int,
                        outcome_hint=self._class_outcomes.get(label),
                    )
                )

        kept = apply_nms(raw_dets, iou_threshold=self._iou_threshold)
        outcome, center_y_norm = _resolve_outcome(kept, self._class_outcomes)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return InferenceResult(
            detections=kept,
            outcome=outcome,
            inference_ms=elapsed_ms,
            target_center_y_px=(center_y_norm * h if center_y_norm is not None else None),
            model_id=self._model_id,
        )


class UltralyticsYoloDetector:
    """Optional Ultralytics YOLO backend (imported lazily only if selected in manifest)."""

    def __init__(
        self,
        *,
        model_id: str,
        weights_path: Path,
        conf_threshold: float = 0.25,
        iou_threshold: float = 0.45,
        class_outcomes: dict[str, FrameOutcome] | None = None,
    ) -> None:
        try:
            from ultralytics import YOLO  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "ultralytics package is required for backend='ultralytics_yolo'"
            ) from exc

        if not weights_path.exists():
            raise FileNotFoundError(f"YOLO weights not found: {weights_path}")
        self._model_id = model_id
        self._model = YOLO(str(weights_path))
        self._conf_threshold = conf_threshold
        self._iou_threshold = iou_threshold
        self._class_outcomes = class_outcomes or {
            "on": FrameOutcome.ON,
            "off": FrameOutcome.OFF,
            "unsure": FrameOutcome.UNSURE,
        }

    @property
    def model_id(self) -> str:
        return self._model_id

    def detect(self, frame_bgr: np.ndarray) -> InferenceResult:
        t0 = time.perf_counter()
        h, w = frame_bgr.shape[:2]
        results = self._model.predict(
            frame_bgr,
            conf=self._conf_threshold,
            iou=self._iou_threshold,
            verbose=False,
        )
        raw_dets: list[Detection] = []
        if results:
            res = results[0]
            names = getattr(res, "names", {}) or {}
            boxes = getattr(res, "boxes", None)
            if boxes is not None:
                for xyxy, conf, cls_idx in zip(
                    boxes.xyxy.tolist(),
                    boxes.conf.tolist(),
                    boxes.cls.tolist(),
                ):
                    x1, y1, x2, y2 = xyxy
                    cid = int(cls_idx)
                    label = str(names.get(cid, f"class_{cid}"))
                    raw_dets.append(
                        Detection(
                            label=label,
                            confidence=float(conf),
                            bbox=(x1 / w, y1 / h, (x2 - x1) / w, (y2 - y1) / h),
                            class_id=cid,
                            outcome_hint=self._class_outcomes.get(label),
                        )
                    )

        kept = apply_nms(raw_dets, iou_threshold=self._iou_threshold)
        outcome, center_y_norm = _resolve_outcome(kept, self._class_outcomes)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return InferenceResult(
            detections=kept,
            outcome=outcome,
            inference_ms=elapsed_ms,
            target_center_y_px=(center_y_norm * h if center_y_norm is not None else None),
            model_id=self._model_id,
        )
