"""Tests for cv.rpc (HELLO/ARM/ACK_STOP/REPLAY) and cv.stop_request retransmission (T22/T29/T39)."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import numpy as np

from ingest.capture import CapturedFrame
from config import CvEndpoints, CvNodeConfig
from schemas import Detection, FrameOutcome
from cv_engine.stub import StubDetector
from main import CvNodeService


def _make_service(tmp_path: Path, *, ack_timeout_ms: int = 1000) -> tuple[CvNodeService, list[tuple[str, dict]]]:
    published: list[tuple[str, dict]] = []

    class _FakeTransport:
        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def publish_event(self, topic: str, payload: dict) -> None:
            published.append((topic, dict(payload)))

        def publish_preview(self, meta: dict, jpeg_bytes: bytes) -> None:
            pass

        def poll_rpc(self) -> None:
            return None

        def send_rpc_reply(self, reply: dict) -> None:
            pass

    cfg = CvNodeConfig(
        endpoints=CvEndpoints(
            cv_pub="tcp://127.0.0.1:0",
            cv_rpc="tcp://127.0.0.1:0",
            cv_frames="tcp://127.0.0.1:0",
            cv_frame_pull="tcp://127.0.0.1:0",
        ),
        capture_source="zmq",
        stop_retry_interval_ms=20,
        stop_ack_timeout_ms=ack_timeout_ms,
        lead_buckets_path=tmp_path / "buckets.json",
        evidence_dir=tmp_path / "evidence",
        audit_log_path=tmp_path / "audit.jsonl",
        save_evidence_jpegs=False,
        inspection_window_frames=10,
        min_valid_frames=10,
    )
    detector = StubDetector(
        default_outcome=FrameOutcome.ON,
        fixed_detections=[Detection(label="on", confidence=0.95, bbox=(0.4, 0.45, 0.2, 0.2))],
    )
    svc = CvNodeService(cfg, detector=detector, transport=_FakeTransport())  # type: ignore[arg-type]
    return svc, published


def _frame() -> CapturedFrame:
    return CapturedFrame(
        frame_bgr=np.zeros((480, 640, 3), dtype=np.uint8),
        jpeg_bytes=b"\xff\xd8\xff",
        width=640,
        height=480,
        captured_at=time.time(),
        camera_id="cam0",
        fps=15.0,
    )


def test_step_logs_idle_heartbeat_when_no_frame(
    tmp_path: Path,
    caplog,
) -> None:
    svc, _ = _make_service(tmp_path)

    with caplog.at_level(logging.INFO):
        svc.step()

    assert "CV heartbeat:" in caplog.text
    assert "model=stub-v0" in caplog.text
    assert "frame_age=never" in caplog.text
    assert "inference_active=False" in caplog.text
    assert "last_inference=none" in caplog.text


def test_t22_t29_stop_retransmit_and_ack_validation(tmp_path: Path) -> None:
    svc, published = _make_service(tmp_path)
    assert svc.handle_rpc({"cmd": "HELLO", "req_id": "1", "session_id": "s1"})["ok"] is True
    assert svc.handle_rpc({"cmd": "ARM", "req_id": "2", "belt_speed_mms": 13.0})["ok"] is True
    assert svc.handle_rpc({"cmd": "START", "req_id": "3"})["ok"] is True

    svc.process_frame(_frame())
    stops = [p for t, p in published if t == "cv.stop_request"]
    assert len(stops) == 1
    first = stops[0]

    # Retransmit after 20 ms -> identical event_id, inspection_id, session_id, seq
    time.sleep(0.03)
    svc._tick_stop_retransmit(time.monotonic())
    stops = [p for t, p in published if t == "cv.stop_request"]
    assert len(stops) == 2
    assert stops[1]["event_id"] == first["event_id"]
    assert stops[1]["inspection_id"] == first["inspection_id"]
    assert stops[1]["seq"] == first["seq"]

    # Mismatched ACK_STOP rejected
    bad = svc.handle_rpc(
        {
            "cmd": "ACK_STOP",
            "req_id": "4",
            "event_id": "wrong",
            "inspection_id": first["inspection_id"],
            "session_id": "s1",
            "seq": first["seq"],
        }
    )
    assert bad["ok"] is False

    # Valid ACK_STOP & idempotent duplicate ACK_STOP
    ok_ack = svc.handle_rpc(
        {
            "cmd": "ACK_STOP",
            "req_id": "5",
            "event_id": first["event_id"],
            "inspection_id": first["inspection_id"],
            "session_id": "s1",
            "seq": first["seq"],
        }
    )
    assert ok_ack["ok"] is True
    assert ok_ack["acknowledged"] is True

    dup_ack = svc.handle_rpc(
        {
            "cmd": "ACK_STOP",
            "req_id": "6",
            "event_id": first["event_id"],
            "inspection_id": first["inspection_id"],
            "session_id": "s1",
            "seq": first["seq"],
        }
    )
    assert dup_ack["ok"] is True

    # Further ticks do NOT retransmit
    count_before = len(published)
    time.sleep(0.03)
    svc._tick_stop_retransmit(time.monotonic())
    assert len(published) == count_before


def test_monitoring_runs_inference_without_stop_logic(tmp_path: Path) -> None:
    svc, published = _make_service(tmp_path)
    assert svc.handle_rpc({"cmd": "HELLO", "req_id": "1", "session_id": "s1"})["ok"] is True
    assert svc.handle_rpc({"cmd": "ARM", "req_id": "2", "belt_speed_mms": 13.0})["ok"] is True

    result = svc.process_frame(_frame())

    assert result is not None
    assert result.detections[0].label == "on"
    assert not any(topic == "cv.stop_request" for topic, _ in published)


def test_health_publishes_live_detection_and_inference_time(tmp_path: Path) -> None:
    svc, published = _make_service(tmp_path)
    svc.handle_rpc({"cmd": "HELLO", "req_id": "1", "session_id": "s1"})
    svc.handle_rpc({"cmd": "ARM", "req_id": "2", "belt_speed_mms": 13.0})
    svc._poll_frame = _frame  # type: ignore[method-assign]

    svc.step()

    health = next(payload for topic, payload in published if topic == "cv.health")
    assert health["inference_active"] is True
    assert health["inference_ms"] >= 0
    assert health["detections"][0]["label"] == "on"


def test_t22_ack_timeout_sets_delivery_fault(tmp_path: Path) -> None:
    svc, _ = _make_service(tmp_path, ack_timeout_ms=30)
    svc.handle_rpc({"cmd": "HELLO", "req_id": "1", "session_id": "s1"})
    svc.handle_rpc({"cmd": "ARM", "req_id": "2", "belt_speed_mms": 13.0})
    svc.handle_rpc({"cmd": "START", "req_id": "3"})
    svc.process_frame(_frame())

    time.sleep(0.05)
    svc._tick_stop_retransmit(time.monotonic())
    status = svc.handle_rpc({"cmd": "STATUS", "req_id": "4"})
    assert status["delivery_fault"] is True
