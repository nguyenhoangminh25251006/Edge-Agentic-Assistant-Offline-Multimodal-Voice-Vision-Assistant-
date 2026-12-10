"""CV inference engine package (manifest loader, stub, and YOLO ONNX backends)."""

from cv_engine.manifest import ModelManifest, load_detector_from_manifest
from cv_engine.stub import StubDetector
from cv_engine.yolo_onnx import OnnxYoloDetector, UltralyticsYoloDetector

__all__ = [
    "ModelManifest",
    "OnnxYoloDetector",
    "StubDetector",
    "UltralyticsYoloDetector",
    "load_detector_from_manifest",
]
