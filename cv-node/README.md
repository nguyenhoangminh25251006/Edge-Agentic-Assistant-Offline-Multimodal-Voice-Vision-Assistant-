# `cv-node` — Standalone EAA Computer Vision Pipeline

Self-contained Computer Vision service implementing the compiled **EAA CV Pipeline v6.2 + Patch Set P1 + P1 Finalization Supplement** specification.

`cv-node` is completely decoupled from `orchestrator`, `hmi-web`, `stt`, and `tts`. It communicates exclusively over ZeroMQ (`cv.pub`, `cv.rpc`, `cv.frames`, `cv_frame.pull`) and can be developed, tested, and deployed independently.

---

## 1. Architecture & Protocol Overview

| Channel | ZMQ Pattern | Direction | Purpose |
|---|---|---|---|
| `cv.pub` | `PUB / SUB` | `cv-node` binds `PUB`; `orchestrator` connects `SUB` | Publishes `cv.stop_request` (50 ms retry until `ACK_STOP`), `cv.inspection` verdicts, and 1 Hz `cv.health`. |
| `cv.rpc` | `REP / REQ` | `cv-node` binds `REP`; `orchestrator` sends `REQ` | Synchronous RPCs: `HELLO`, `ARM`, `DISARM`, `START`, `STOP`, `STATUS`, `ACK_STOP`, `REPLAY`. |
| `cv.frames` | `PULL / PUSH` | `cv-node` binds `PULL` (when `EAA_CV_CAPTURE_SOURCE=zmq`) | Frame ingress `[meta_json, jpeg_bytes]` with application-level drain-newest freshness. |
| `cv_frame.pull` | `PUSH / PULL` | `cv-node` connects `PUSH`; `orchestrator` binds `PULL` | Best-effort live MJPEG preview stream (`[meta_json, jpeg_bytes]`). |

### Directory Layout
```text
cv-node/
├── Dockerfile
├── requirements.txt
├── pytest.ini
├── config/
│   └── model_manifest.example.yaml   # Template manifest for plugging in YOLO weights
├── scripts/
│   └── standalone_demo.py            # Zero-dependency end-to-end ZMQ smoke test
├── cv_node/
│   ├── __main__.py                   # Entry point: python -m cv_node
│   ├── config.py                     # CvNodeConfig & EAA_CV_* environment variables
│   ├── contracts.py                  # DetectorBackend protocol, Detection, FrameOutcome
│   ├── schemas.py                    # Wire schemas (cv.stop_request, cv.inspection, cv.health, RPC)
│   ├── nms.py                        # [0, 1] [x, y, w, h] clamping + NMS (IoU > 0.45)
│   ├── capture.py                    # UVC capture thread & ZMQ PULL drain-newest ingress
│   ├── stop_lead.py                  # Adaptive stop lead + 12-60 mm/s validation + bucket JSON
│   ├── voting.py                     # Tri-state voting (on/off/unsure/no_module -> verdict)
│   ├── replay_ring.py                # Bounded 64-event in-memory replay buffer (no JPEGs)
│   ├── evidence.py                   # Evidence JPEG directory & local JSONL audit log
│   ├── transport.py                  # ZMQ PUB / REP / PUSH socket wrapper
│   ├── service.py                    # CvNodeService main loop
│   └── inference/
│       ├── manifest.py               # ModelManifest loader
│       ├── stub.py                   # StubDetector (runnable without weights)
│       └── yolo_onnx.py              # OnnxYoloDetector (cv2.dnn) & UltralyticsYoloDetector
└── tests/                            # Standalone unit & acceptance tests (T16, T21, T22, T29, T43)
```

---

## 2. Quickstart: Divided Test & Demo Flows

### Flow A — "With Nothing" (Standalone `cv-node`, No Orchestrator / Camera / Weights)
Use this flow to develop or verify `cv-node` completely on its own:

1. **Install dependencies:**
   ```bash
   cd cv-node
   pip install -r requirements.txt
   ```
2. **Run the standalone unit & acceptance suite** (T16 voting, T21 replay ring, T22 `ACK_STOP`, T29 retry, T43 adaptive lead & 12–60 mm/s bounds, NMS & manifest, ZMQ drain-newest):
   ```bash
   cd cv-node
   pytest -v
   ```
3. **Run the standalone end-to-end ZMQ smoke demo** (real `cv.pub` + `cv.rpc` sockets, `StubDetector`, synthetic frames; drives `HELLO -> ARM -> START -> cv.stop_request -> ACK_STOP -> cv.inspection -> REPLAY`):
   ```bash
   cd cv-node
   python scripts/standalone_demo.py
   ```
4. **Run the standalone service** (listens on `cv.pub` / `cv.rpc` / `cv_frame.pull`):
   ```bash
   cd cv-node
   python -m cv_node
   ```

### Flow B — "With Everything" (Full `cv-node` ↔ `orchestrator` ↔ `SafetyInvariantArbiter` ↔ SQLite ↔ `mcu_sim` / Docker)
Use this flow to verify the full system integration:

1. **Run the orchestrator + arbiter + SQLite CV integration suite:**
   ```bash
   cd orchestrator
   python -m pytest tests/unit_tests/cv_coordinator_test.py tests/unit_tests/safety_arbiter_test.py -v
   ```
2. **Run the full-pipeline local demo (no Docker required):**
   ```bash
   python orchestrator/scripts/demo_cv_pipeline.py
   ```
   Wires `CvNodeService` ↔ `CvCoordinator` ↔ `CvInspectionStore` (SQLite WAL) ↔ `FSMEngine` ↔ `SafetyInvariantArbiter` over real ZeroMQ sockets.
3. **Run the full containerized stack** (`container-cv` + `container-orchestrator` + `container-sim` + `container-web` + `container-stt` + `container-tts`):
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.pi3b-sim.yml up --build
   ```
   *(To run with your real trained model, set `EAA_CV_MODEL_MANIFEST=/app/volumes/model_weights/cv/model_manifest.yaml` before `docker compose up`.)*

---

## 3. Plugging In Your Trained Model (Zero Pipeline Changes)

`cv-node` supports two drop-in paths:

### Option A: Manifest + YOLO Weights (Recommended, No Code Changes)
1. Export your trained YOLO model to **ONNX** (`.onnx`, uses `opencv-python-headless` `cv2.dnn` with no PyTorch/Ultralytics dependency) or keep `.pt` (requires installing `ultralytics` in `cv-node/requirements.txt`).
2. Copy `cv-node/config/model_manifest.example.yaml` to `volumes/model_weights/cv/model_manifest.yaml` and place your weights file (e.g., `best.onnx`) in the same folder:
   ```yaml
   model_id: pcb-inspector-v1
   backend: onnx_yolo          # "stub" | "onnx_yolo" | "ultralytics_yolo"
   weights_path: ./best.onnx   # resolved relative to this manifest file
   input_size: [640, 640]
   conf_threshold: 0.25
   iou_threshold: 0.45

   # Class index order emitted by your YOLO model
   class_names:
     - on
     - off
     - unsure

   # Map each model class name to a tri-state vote bucket: on | off | unsure | no_module
   class_outcomes:
     on: on
     off: off
     unsure: unsure
   ```
3. Point `EAA_CV_MODEL_MANIFEST` to the manifest:
   ```bash
   export EAA_CV_MODEL_MANIFEST=/app/volumes/model_weights/cv/model_manifest.yaml
   ```
   (When using `docker-compose.yml`, `./volumes/model_weights/cv` is mounted at `/app/volumes/model_weights/cv:ro`.)

### Option B: Custom Python `DetectorBackend`
If you need custom pre/post-processing, implement the 1-method `DetectorBackend` protocol in `cv_node/contracts.py`:
```python
from cv_node.contracts import Detection, FrameOutcome, InferenceResult

class MyCustomDetector:
    @property
    def model_id(self) -> str:
        return "my-custom-v1"

    def detect(self, frame_bgr) -> InferenceResult:
        # Return normalized [x, y, w, h] boxes in [0.0, 1.0]
        return InferenceResult(
            detections=[Detection(label="on", confidence=0.92, bbox=(0.3, 0.4, 0.2, 0.2))],
            outcome=FrameOutcome.ON,
            inference_ms=12.5,
            target_center_y_px=frame_bgr.shape[0] * 0.5,
            model_id=self.model_id,
        )
```
Pass it directly to `CvNodeService(cfg, detector=MyCustomDetector())`.

---

## 4. Environment Variables Reference

| Variable | Default | Description |
|---|---|---|
| `EAA_IPC_DIR` | `/tmp/eaa` | IPC socket directory (Linux/Docker); Windows defaults to `tcp://127.0.0.1:5570-5572`. |
| `EAA_CV_PUB_ENDPOINT` | `ipc://<ipc>/cv.pub` | Override ZMQ PUB endpoint. |
| `EAA_CV_RPC_ENDPOINT` | `ipc://<ipc>/cv.rpc` | Override ZMQ REP endpoint. |
| `EAA_CV_FRAMES_ENDPOINT` | `ipc://<ipc>/cv.frames` | Override ZMQ PULL endpoint (`zmq` capture mode). |
| `EAA_CV_FRAME_PULL_ENDPOINT` | `ipc://<ipc>/cv_frame.pull` | Override live preview PUSH endpoint. |
| `EAA_CV_CAPTURE_SOURCE` | `uvc` | `uvc` (OpenCV camera) or `zmq` (ZMQ PULL ingress). |
| `EAA_CV_UVC_DEVICE` | `/dev/video0` | Video device path or integer index (`0`). |
| `EAA_CV_MODEL_MANIFEST` | *(unset -> StubDetector)* | Path to `model_manifest.yaml` / `.json`. |
| `EAA_CV_DEFAULT_SPEED_MMS` | `13.0` | Default belt speed (must be in `[12.0, 60.0]`). |
| `EAA_CV_MAX_VALIDATED_SPEED_MMS` | `13.0` | HIL-validated speed cap (`ARM`/`START` reject higher speeds). |
| `EAA_CV_LEAD_PX_PER_MMS` | `2.0` | Initial stop-lead slope (`px` per `mm/s`). |
| `EAA_CV_LEAD_GAIN` | `0.5` | Adaptive stop-lead update gain. |
| `EAA_CV_LEAD_MAX_PX` | `160.0` | Upper clamp for adaptive stop lead (`px`). |
| `EAA_CV_LEAD_BUCKETS_PATH` | `volumes/data/cv_lead_buckets.json` | Persisted per-speed lead buckets. |
| `EAA_CV_MIN_VALID_FRAMES` | `10` | Minimum `on + off + unsure` frames before `BOARD_NOT_ALIGNED`. |
| `EAA_CV_PASS_RATIO` / `EAA_CV_FAIL_RATIO` | `0.80` / `0.80` | Tri-state voting thresholds in `(0.5, 1.0]`. |
| `EAA_CV_WINDOW_FRAMES` | `15` | Frames collected per inspection window. |
| `EAA_CV_STOP_RETRY_MS` | `50` | `cv.stop_request` retransmission interval until `ACK_STOP`. |
| `EAA_CV_STOP_ACK_TIMEOUT_MS` | `1000` | Timeout before logging `delivery_fault`. |
| `EAA_CV_EVIDENCE_DIR` | `volumes/data/cv_evidence` | Directory for saved inspection JPEGs. |
| `EAA_CV_AUDIT_LOG` | `volumes/data/cv_audit.jsonl` | Local JSONL audit log path. |
| `EAA_LOG_LEVEL` | `INFO` | Python logging level. |
