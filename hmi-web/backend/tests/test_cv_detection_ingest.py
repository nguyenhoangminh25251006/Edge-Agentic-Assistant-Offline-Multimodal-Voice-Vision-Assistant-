import asyncio
import json

from app.ingest import OrchestratorIngest
from app.schemas import CvDetectionSnapshot


class _StateCapture:
    def __init__(self) -> None:
        self.cv_detection: CvDetectionSnapshot | None = None

    def touch(self) -> None:
        pass

    def set_cv_detection(self, result: CvDetectionSnapshot) -> None:
        self.cv_detection = result


def test_cv_detection_message_is_ingested() -> None:
    state = _StateCapture()
    ingest = object.__new__(OrchestratorIngest)
    ingest._state = state
    ingest.stats = {"received": 0, "invalid": 0, "unknown_topic": 0}
    ingest._json_handlers = {
        "hmi.cv_detection": (CvDetectionSnapshot, state.set_cv_detection),
    }

    asyncio.run(
        ingest._dispatch(
            [
                b"hmi.cv_detection",
                json.dumps(
                    {
                        "model_id": "module_v5",
                        "inference_active": True,
                        "inference_ms": 562.1,
                        "detections": [
                            {
                                "label": "esp32_module",
                                "confidence": 0.97,
                                "bbox": [0.2, 0.1, 0.6, 0.8],
                                "class_id": 0,
                            }
                        ],
                    }
                ).encode(),
            ]
        )
    )

    assert state.cv_detection is not None
    assert state.cv_detection.model_id == "module_v5"
    assert state.cv_detection.detections[0].bbox == (0.2, 0.1, 0.6, 0.8)
