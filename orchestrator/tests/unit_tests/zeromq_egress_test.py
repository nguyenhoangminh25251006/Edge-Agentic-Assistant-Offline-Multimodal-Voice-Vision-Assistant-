"""Unit tests for outbound ZeroMQ publishers: TTSPublisher (tts.pull) and HmiPublisher (hmi.pub)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
import zmq

_ORCH_DIR = str(Path(__file__).resolve().parents[2])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from config import OrchestratorSettings
from constants.zmq_topics import HmiEndpoints, TTSEndpoints
from hmi_publisher import HmiPublisher
from schemas.bridge import BridgeHealth, LinkState, McuState, TelemetryFrame
from schemas.events import CVFramePayload
from schemas.fsm import SystemState
from tts_client import TTSPriority, TTSPublisher, TTSRequestPayload


def _poll_json(pull_sock: zmq.Socket, *, timeout_ms: int = 1000) -> dict:
    poller = zmq.Poller()
    poller.register(pull_sock, zmq.POLLIN)
    events = dict(poller.poll(timeout_ms))
    assert pull_sock in events, "Timed out waiting for ZeroMQ message"
    return pull_sock.recv_json()


# ---------------------------------------------------------------------------
# TTSPublisher (tts.pull)
# ---------------------------------------------------------------------------


def test_tts_publisher_sends_json_and_supports_runtime_mute(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    endpoint = TTSEndpoints.default(ipc_dir).tts_pull
    ipc_dir.mkdir(parents=True, exist_ok=True)

    ctx = zmq.Context()
    pull_sock = ctx.socket(zmq.PULL)
    pull_sock.setsockopt(zmq.LINGER, 0)
    pull_sock.bind(endpoint)

    observed: list[TTSRequestPayload] = []
    pub = TTSPublisher(endpoint=endpoint, enabled=True, on_request=observed.append)
    pub.start()

    try:
        # 1. Normal enabled send
        req1 = pub.speak("Conveyor started.", priority=TTSPriority.HIGH, preempt=True)
        msg1 = _poll_json(pull_sock)
        assert msg1["request_id"] == req1.request_id
        assert msg1["text"] == "Conveyor started."
        assert msg1["priority"] == int(TTSPriority.HIGH)
        assert msg1["preempt"] is True
        assert pub.sent_count == 1

        # 2. Runtime mute: on_request still fires, ZeroMQ socket does not send
        pub.set_enabled(False)
        pub.speak("Muted message.", priority=TTSPriority.NORMAL)
        assert len(observed) == 2
        with pytest.raises(zmq.Again):
            pull_sock.recv_json(flags=zmq.NOBLOCK)

        # 3. Runtime unmute resumes ZeroMQ delivery
        pub.set_enabled(True)
        req3 = pub.speak("Resumed speech.", priority=TTSPriority.LOW)
        msg3 = _poll_json(pull_sock)
        assert msg3["request_id"] == req3.request_id
        assert msg3["text"] == "Resumed speech."
    finally:
        pub.close()
        pull_sock.close(linger=0)
        ctx.term()


def test_tts_publisher_nonblocking_when_consumer_offline(tmp_path: Path) -> None:
    endpoint = TTSEndpoints.default(tmp_path / "ipc").tts_pull
    pub = TTSPublisher(endpoint=endpoint, enabled=True)
    pub.start()
    try:
        # With no PULL consumer connected, NOBLOCK must not block or raise;
        # once SNDHWM (50) fills, excess messages are dropped cleanly.
        for i in range(60):
            req = pub.speak(
                f"Emergency stop active {i}.",
                priority=TTSPriority.CRITICAL,
                preempt=True,
            )
            assert req.text == f"Emergency stop active {i}."
        assert pub.sent_count + pub.dropped_count == 60
        assert pub.dropped_count > 0
    finally:
        pub.close()


# ---------------------------------------------------------------------------
# HmiPublisher (hmi.pub)
# ---------------------------------------------------------------------------


def test_hmi_publisher_multipart_topics_and_schemas(tmp_path: Path) -> None:
    ipc_dir = tmp_path / "ipc"
    endpoint = HmiEndpoints.default(ipc_dir).hmi_pub

    pub = HmiPublisher(endpoint=endpoint, enabled=True, station_id="CVY001")
    pub.start()

    ctx = zmq.Context()
    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.LINGER, 0)
    sub.setsockopt(zmq.SUBSCRIBE, b"hmi.")
    sub.connect(endpoint)

    try:
        # Handle PUB/SUB slow-joiner window by probing until subscriber receives hmi.state
        deadline = time.monotonic() + 2.0
        received: list[list[bytes]] = []
        while time.monotonic() < deadline and not received:
            pub.publish_state(
                SystemState.RUNNING,
                previous=SystemState.IDLE,
                trigger="start_cmd",
                origin="ui",
            )
            if sub.poll(50, zmq.POLLIN):
                received.append(sub.recv_multipart())

        assert len(received) >= 1
        assert received[0][0] == b"hmi.state"
        state_payload = json.loads(received[0][1])
        assert state_payload["previous"] == "idle"
        assert state_payload["current"] == "running"
        assert state_payload["trigger"] == "start_cmd"

        # Publish remaining typed HMI messages
        frame = TelemetryFrame(
            mcu_state=McuState.RUNNING,
            fault_reason=0,
            setpoint_mms=120,
            speed_mms=118,
            current_ma=850,
            temp_c10=342,
            sensor_status=0x3F,
            pwm_pm=500,
            flags=0x37,
            tick_ms=1000,
            seq=1,
        )
        health = BridgeHealth(link_state=LinkState.UP, session_id=1, telemetry_frames_rx=10)
        cv = CVFramePayload(
            camera_id="cam0",
            detected_objects=["capacitor_ok"],
            confidence=0.95,
            jam_suspected=False,
        )

        assert pub.publish_telemetry(frame, setpoint_mms=120) is True
        assert pub.publish_event(description="Belt started", severity="INFO", source="ui") is True
        assert pub.publish_voice(speaker="operator", text="start belt", intent="CMD_START", confidence=0.96) is True
        assert pub.publish_voice_status(mic_active=True, listening=True, noise_floor_dba=62.5) is True
        assert pub.publish_inspection(cv, event_id="ev-1") is True
        assert pub.publish_diagnostics(health, frame, settings=OrchestratorSettings(), uptime_s=5.0) is True
        assert pub.publish_snapshot("ev-1", b"\xff\xd8\xff\xd9") is True

        by_topic: dict[str, list[bytes]] = {}
        drain_deadline = time.monotonic() + 1.5
        expected_topics = {
            "hmi.telemetry",
            "hmi.event",
            "hmi.voice",
            "hmi.voice_status",
            "hmi.inspection",
            "hmi.diagnostics",
            "hmi.snapshot",
        }
        while time.monotonic() < drain_deadline and not (expected_topics <= by_topic.keys()):
            if sub.poll(50, zmq.POLLIN):
                parts = sub.recv_multipart()
                by_topic[parts[0].decode("utf-8")] = parts

        assert expected_topics <= by_topic.keys()

        telem = json.loads(by_topic["hmi.telemetry"][1])
        assert telem["belt_speed_mms"] == 118.0
        assert telem["motor_current_a"] == 0.85
        assert telem["estop_closed"] is True
        assert telem["sensors"]["photoelectric"] == "clear"

        insp = json.loads(by_topic["hmi.inspection"][1])
        assert insp["verdict"] == "PASS"
        assert insp["slots"][0]["status"] == "present"

        diag = json.loads(by_topic["hmi.diagnostics"][1])
        assert diag["bridge"]["link_state"] == "up"
        assert diag["mcu"]["model"] == "STM32U585"

        snap_parts = by_topic["hmi.snapshot"]
        assert len(snap_parts) == 3
        assert snap_parts[2] == b"\xff\xd8\xff\xd9"
    finally:
        sub.close(linger=0)
        ctx.term()
        pub.close()


def test_hmi_publisher_disabled_noop(tmp_path: Path) -> None:
    pub = HmiPublisher(endpoint=HmiEndpoints.default(tmp_path / "ipc").hmi_pub, enabled=False)
    pub.start()
    try:
        assert pub.publish_voice(speaker="assistant", text="Hello") is False
        assert pub.sent_count == 0
    finally:
        pub.close()
