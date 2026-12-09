"""Pluggable model inference backends and manifest loader."""

from cv_node.inference.manifest import ModelManifest, load_detector_from_manifest
from cv_node.inference.stub import StubDetector
from cv_node.inference.yolo_onnx import OnnxYoloDetector, UltralyticsYoloDetector

__all__ = [
    "ModelManifest",
    "OnnxYoloDetector",
    "StubDetector",
    "UltralyticsYoloDetector",
    "load_detector_from_manifest",
]
