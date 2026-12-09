"""demo_cv_pipeline.py — End-to-end Flow B ("With Everything") demo without Docker.

Wires together:
  - cv-node: CvNodeService (real ZMQ cv.pub + cv.rpc, StubDetector, synthetic frames)
  - orchestrator: CvCoordinator + CvInspectionStore (SQLite WAL) + FSMEngine + SafetyInvariantArbiter

Demonstrates the full cycle:
  IDLE -> START -> RUNNING -> cv.stop_request -> SQLite persist -> PAUSE -> ACK_STOP
  -> 15-frame inspection -> PASS verdict -> SQLite persist -> Arbiter-gated RESUME -> RUNNING
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import zmq
import zmq.asyncio

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "orchestrator"))
sys.path.insert(0, str(ROOT / "cv-node"))

from constants.zmq_topics import TOPIC_CV_HEALTH, TOPIC_CV_INSPECTION, TOPIC_CV_STOP_REQUEST
from cv_coordinator import CvCoordinator, CvRpcClient
from cv_node.capture import CapturedFrame
from cv_node.config import CvEndpoints as CvNodeEndpoints
from cv_node.config import CvNodeConfig
from cv_node.contracts import Detection, FrameOutcome
from cv_node.inference.stub import StubDetector
from cv_node.service import CvNodeService
from db_client.cv_store import CvInspectionStore
from db_client.database import Database
from fsm.engine import FSMEngine
from safety.arbiter import SafetyInvariantArbiter
from schemas.arbiter import SensorReading
from schemas.fsm import Action, FsmEvent, FsmTrigger, SystemState


class _NominalSensor:
    async def latest(self) -> SensorReading:
        return SensorReading(
            estop_closed=True,
            pe_clear=True,
            motor_current_ma=650.0,
            infrared_temp_celsius=32.0,
            motor_enabled=True,
            sensors_ok=True,
            conveyor_speed_mms=13.0,
            sensor_timestamp_ms=100,
            last_frame_age_ms=5.0,
            link_state="UP",
            hb_valid=True,
            fault_latched=False,
        )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def run_demo() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        pub_ep = f"tcp://127.0.0.1:{_free_port()}"
        rpc_ep = f"tcp://127.0.0.1:{_free_port()}"

        # 1. Start cv-node
        cv_cfg = CvNodeConfig(
            endpoints=CvNodeEndpoints(
                cv_pub=pub_ep,
                cv_rpc=rpc_ep,
                cv_frames="tcp://127.0.0.1:16572",
                cv_frame_pull="",
            ),
            capture_source="zmq",
            preview_enabled=False,
            lead_buckets_path=tmp_dir / "buckets.json",
            evidence_dir=tmp_dir / "evidence",
            audit_log_path=tmp_dir / "audit.jsonl",
            save_evidence_jpegs=False,
            inspection_window_frames=10,
            min_valid_frames=10,
        )
        detector = StubDetector(
            model_id="demo-pcb-v1",
            default_outcome=FrameOutcome.ON,
            fixed_detections=[Detection(label="on", confidence=0.96, bbox=(0.4, 0.45, 0.2, 0.2))],
        )
        cv_service = CvNodeService(cv_cfg, detector=detector)
        cv_service.start(start_capture=False)
        cv_thread = threading.Thread(target=cv_service.run_forever, daemon=True)
        cv_thread.start()

        # 2. Start orchestrator components (DB, FSM, Arbiter, CvCoordinator)
        db = Database(tmp_dir / "eaa_demo.db")
        await db.connect()
        store = CvInspectionStore(db)
        fsm = FSMEngine(initial_state=SystemState.IDLE)
        arbiter = SafetyInvariantArbiter(_NominalSensor())
        rpc_client = CvRpcClient(rpc_ep, timeout_ms=1500)

        async def _dispatch_pause(event_id: str, inspection_id: str) -> bool:
            dec = await arbiter.evaluate(Action.PAUSE, origin="cv", payload={"event_id": event_id})
            if not dec.permitted:
                return False
            await fsm.process(
                FsmEvent(
                    trigger=FsmTrigger.PAUSE_CMD,
                    origin="cv",
                    payload={"event_id": event_id, "inspection_id": inspection_id},
                    timestamp=time.time(),
                )
            )
            return True

        async def _dispatch_resume(event_id: str, inspection_id: str, session_id: str) -> bool:
            payload = {
                "event_id": event_id,
                "inspection_id": inspection_id,
                "session_id": session_id,
                "inspecting": fsm.state == SystemState.PAUSED,
                "replayed": False,
            }
            dec = await arbiter.evaluate(Action.RESUME, origin="cv", payload=payload)
            if not dec.permitted:
                return False
            await fsm.process(
                FsmEvent(
                    trigger=FsmTrigger.RESUME_CMD,
                    origin="cv",
                    payload=payload,
                    timestamp=time.time(),
                )
            )
            return True

        hmi_events: list[dict[str, Any]] = []

        async def _publish_hmi(payload: dict[str, Any]) -> None:
            hmi_events.append(payload)

        coord = CvCoordinator(
            store=store,
            arbiter=arbiter,
            rpc_client=rpc_client,
            get_fsm_state=lambda: fsm.state,
            dispatch_pause=_dispatch_pause,
            dispatch_resume=_dispatch_resume,
            publish_hmi=_publish_hmi,
        )

        # Subscribe to cv.pub
        ctx = zmq.asyncio.Context.instance()
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        for topic in (TOPIC_CV_STOP_REQUEST, TOPIC_CV_INSPECTION, TOPIC_CV_HEALTH):
            sub.setsockopt_string(zmq.SUBSCRIBE, topic)
        sub.connect(pub_ep)

        await asyncio.sleep(0.15)  # allow ZMQ PUB/SUB slow-joiner

        # 3. Bring belt to RUNNING & arm CV
        await fsm.process(
            FsmEvent(trigger=FsmTrigger.START_CMD, origin="ui", payload={}, timestamp=time.time())
        )
        print("FSM state:", fsm.state.value)
        print("HELLO:", await coord.hello("full-demo-session"))
        print("ARM:  ", await coord.arm(13.0))
        print("START:", await coord.start())

        frame = CapturedFrame(
            frame_bgr=np.zeros((480, 640, 3), dtype=np.uint8),
            jpeg_bytes=b"\xff\xd8\xff",
            width=640,
            height=480,
            captured_at=time.time(),
            camera_id="cam0",
            fps=15.0,
        )

        # 4. Trigger stop_request -> orchestrator persists, pauses FSM, and sends ACK_STOP
        cv_service.process_frame(frame)
        while fsm.state != SystemState.PAUSED:
            t_b, b_b = await sub.recv_multipart()
            await coord.handle_cv_message(t_b.decode("utf-8"), json.loads(b_b.decode("utf-8")))
        print("After stop_request -> FSM state:", fsm.state.value, "active_token:", coord.active_token.inspection_id)

        # 5. Feed inspection window -> PASS verdict -> SQLite persist -> Arbiter RESUME
        for _ in range(10):
            cv_service.process_frame(frame)
        while fsm.state != SystemState.RUNNING:
            t_b, b_b = await sub.recv_multipart()
            await coord.handle_cv_message(t_b.decode("utf-8"), json.loads(b_b.decode("utf-8")))

        print("After verdict -> FSM state:", fsm.state.value, "HMI verdict:", hmi_events[0]["verdict"])
        row = await store.get_inspection(hmi_events[0]["inspection_id"])
        print("SQLite row:", row)

        sub.close(linger=0)
        rpc_client.close()
        await db.close()
        cv_service.request_stop()
        cv_thread.join(timeout=2.0)

    print("Full pipeline Flow B demo PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_demo()))
