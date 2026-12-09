"""Tests for NMS bounds validation (§2.1) and ModelManifest loading."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from cv_node.contracts import Detection, FrameOutcome
from cv_node.inference.manifest import load_detector_from_manifest
from cv_node.nms import apply_nms


def test_nms_clamping_and_iou_suppression() -> None:
    dets = [
        Detection(label="on", confidence=0.9, bbox=(-0.1, 0.1, 0.5, 0.5)),
        Detection(label="on", confidence=0.8, bbox=(0.0, 0.1, 0.45, 0.5)),  # high overlap -> suppressed
        Detection(label="off", confidence=0.7, bbox=(0.6, 0.6, 0.5, 0.5)),  # clamped to [0.6,0.6,0.4,0.4]
        Detection(label="bad", confidence=0.99, bbox=(1.2, 1.2, 0.2, 0.2)),  # out of bounds -> dropped
    ]
    kept = apply_nms(dets, iou_threshold=0.45)
    assert len(kept) == 2
    assert kept[0].label == "on"
    assert kept[0].bbox == (0.0, 0.1, 0.4, 0.5)
    assert kept[1].label == "off"
    assert kept[1].bbox == (0.6, 0.6, 0.4, 0.4)


def test_stub_manifest_loads_and_runs(tmp_path: Path) -> None:
    manifest = tmp_path / "model_manifest.yaml"
    manifest.write_text("model_id: test-stub\nbackend: stub\n", encoding="utf-8")
    det = load_detector_from_manifest(manifest)
    assert det.model_id == "test-stub"
    res = det.detect(np.zeros((480, 640, 3), dtype=np.uint8))
    assert res.outcome == FrameOutcome.NO_MODULE
