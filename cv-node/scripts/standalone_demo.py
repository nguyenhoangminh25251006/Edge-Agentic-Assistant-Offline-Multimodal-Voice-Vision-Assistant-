"""standalone_demo.py — Run & verify cv-node end-to-end with zero external dependencies.

Starts CvNodeService over real ZeroMQ sockets (cv.pub + cv.rpc) with a
synthetic detector and simulated frames, then drives a full:
  HELLO -> ARM -> START -> cv.stop_request -> ACK_STOP -> cv.inspection -> REPLAY
cycle as a standalone smoke test.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import zmq

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cv_node.capture import CapturedFrame
from cv_node.config import CvEndpoints, CvNodeConfig
from cv_node.contracts import Detection, FrameOutcome
from cv_node.inference.stub import StubDetector
from cv_node.service import CvNodeService


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        endpoints = CvEndpoints(
            cv_pub="tcp://127.0.0.1:15570",
            cv_rpc="tcp://127.0.0.1:15571",
            cv_frames="tcp://127.0.0.1:15572",
            cv_frame_pull="",
        )
        cfg = CvNodeConfig(
            endpoints=endpoints,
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
            model_id="demo-stub",
            default_outcome=FrameOutcome.ON,
            fixed_detections=[Detection(label="on", confidence=0.95, bbox=(0.4, 0.45, 0.2, 0.2))],
        )
        svc = CvNodeService(cfg, detector=detector)
        svc.start(start_capture=False)

        t = threading.Thread(target=svc.run_forever, daemon=True)
        t.start()

        ctx = zmq.Context.instance()
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        sub.setsockopt(zmq.RCVTIMEO, 1000)
        sub.setsockopt_string(zmq.SUBSCRIBE, "cv.")
        sub.connect(endpoints.cv_pub)

        req = ctx.socket(zmq.REQ)
        req.setsockopt(zmq.LINGER, 0)
        req.setsockopt(zmq.RCVTIMEO, 1000)
        req.connect(endpoints.cv_rpc)

        def rpc(cmd: str, **params) -> dict:
            req.send(json.dumps({"cmd": cmd, "req_id": f"r_{cmd}", **params}).encode("utf-8"))
            return json.loads(req.recv().decode("utf-8"))

        time.sleep(0.1)  # allow ZMQ PUB/SUB slow-joiner
        print("1. HELLO:", rpc("HELLO", session_id="demo-session"))
        print("2. ARM:  ", rpc("ARM", belt_speed_mms=13.0))
        print("3. START:", rpc("START"))

        frame = CapturedFrame(
            frame_bgr=np.zeros((480, 640, 3), dtype=np.uint8),
            jpeg_bytes=b"\xff\xd8\xff",
            width=640,
            height=480,
            captured_at=time.time(),
            camera_id="demo-cam",
            fps=15.0,
        )

        # Trigger stop_request
        svc.process_frame(frame)
        stop_ev = None
        for _ in range(10):
            topic_b, body_b = sub.recv_multipart()
            topic = topic_b.decode("utf-8")
            body = json.loads(body_b.decode("utf-8"))
            if topic == "cv.stop_request":
                stop_ev = body
                break
        assert stop_ev is not None, "Expected cv.stop_request"
        print("4. STOP_REQ seq=", stop_ev["seq"], "inspection_id=", stop_ev["inspection_id"])

        ack = rpc(
            "ACK_STOP",
            event_id=stop_ev["event_id"],
            inspection_id=stop_ev["inspection_id"],
            session_id=stop_ev["session_id"],
            seq=stop_ev["seq"],
        )
        print("5. ACK_STOP:", ack)

        # Feed 10 inspection frames -> PASS verdict
        for _ in range(10):
            svc.process_frame(frame)
        verdict_ev = None
        for _ in range(10):
            topic_b, body_b = sub.recv_multipart()
            topic = topic_b.decode("utf-8")
            body = json.loads(body_b.decode("utf-8"))
            if topic == "cv.inspection":
                verdict_ev = body
                break
        assert verdict_ev is not None, "Expected cv.inspection"
        print("6. VERDICT:", verdict_ev["verdict"], "counts=", verdict_ev["counts"])

        replay = rpc("REPLAY", session_id="demo-session", from_seq=1)
        print("7. REPLAY count=", len(replay["events"]), "range=", (replay["oldest_seq"], replay["newest_seq"]))

        svc.request_stop()
        t.join(timeout=2.0)
        sub.close(linger=0)
        req.close(linger=0)
    print("Standalone demo PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
