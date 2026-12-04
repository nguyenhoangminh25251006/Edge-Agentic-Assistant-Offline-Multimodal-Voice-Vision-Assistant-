"""ZeroMQ dispatch test: listens for live JSON events emitted by the STT voice pipeline."""
import json
import os
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import zmq  # type: ignore
from config import ZMQ_ENDPOINT
from schemas import VoiceIntentEvent, VoiceStopEvent
from zmq_client import TTSPlaybackGate, ZMQPusher


def run_listener(endpoint: str = ZMQ_ENDPOINT) -> None:
    """Run interactive ZeroMQ PULL listener to monitor live events from the pipeline."""
    context = zmq.Context()
    receiver = context.socket(zmq.PULL)
    try:
        receiver.bind(endpoint)
    except zmq.error.ZMQError as exc:
        print(f"[test_zeromq_dispatch] Could not bind to {endpoint}: {exc}")
        print("  Hint: An existing receiver process is already listening on this port.")
        receiver.close()
        context.term()
        return

    print("=" * 70)
    print("ZEROMQ DISPATCH LISTENER")
    print(f"Listening on {endpoint}...")
    print("Waiting for events from 'python main.py' (Ctrl+C to stop)...")
    print("=" * 70 + "\n")

    try:
        while True:
            data: dict = receiver.recv_json()
            event_type = data.get("event_type", "UNKNOWN")
            seq = data.get("seq", 0)
            conf = data.get("confidence", 0.0)

            if event_type == "VOICE_STOP_DETECTED":
                print(f"[EVENT] >>> SAFETY STOP DETECTED (seq={seq}) <<<")
                print(f"        Confidence : {conf * 100:.1f}%")
                print(f"        Timestamp  : {data.get('timestamp')}")
                print(f"        Raw JSON   : {json.dumps(data)}\n")
            elif event_type == "VOICE_INTENT":
                print(f"[EVENT] --- COMMAND INTENT (seq={seq}) ---")
                print(f"        Intent     : {data.get('intent')}")
                print(f"        Transcript : \"{data.get('raw_transcript')}\"")
                print(f"        Confidence : {conf * 100:.1f}%")
                print(f"        Latency    : {data.get('latency_ms', 0.0):.1f} ms")
                print(f"        Parameters : {data.get('parameters')}")
                print(f"        Raw JSON   : {json.dumps(data)}\n")
            elif event_type == "VOICE_WAKE_DETECTED":
                print(f"[EVENT] ... WAKE WORD DETECTED (seq={seq}) ...")
                print(f"        Phrase     : '{data.get('wake_phrase')}'")
                print(f"        Confidence : {conf * 100:.1f}%\n")
            else:
                print(f"[EVENT] Generic: {json.dumps(data)}\n")

    except KeyboardInterrupt:
        print("\n[test_zeromq_dispatch] Listener stopped.")
    finally:
        receiver.close()
        context.term()


def test_zeromq_pipeline_dispatch():
    """Unit test verifying that ZMQPusher publishes conforming JSON events to a PULL receiver."""
    test_endpoint = "tcp://127.0.0.1:15577"
    ctx = zmq.Context()
    pull = ctx.socket(zmq.PULL)
    pull.bind(test_endpoint)

    try:
        pusher = ZMQPusher(endpoint=test_endpoint)

        stop_ev = VoiceStopEvent(seq=1, confidence=0.98)
        pusher.publish_event(stop_ev)

        intent_ev = VoiceIntentEvent(
            seq=2,
            raw_transcript="start conveyor",
            intent="CMD_START",
            confidence=0.95,
            latency_ms=32.1,
            parameters={},
        )
        pusher.publish_event(intent_ev)

        # Receive and assert payloads
        ev1 = pull.recv_json(flags=0)
        assert ev1["event_type"] == "VOICE_STOP_DETECTED"
        assert ev1["seq"] == 1
        assert ev1["confidence"] == 0.98

        ev2 = pull.recv_json(flags=0)
        assert ev2["event_type"] == "VOICE_INTENT"
        assert ev2["intent"] == "CMD_START"
        assert ev2["raw_transcript"] == "start conveyor"
        assert ev2["seq"] == 2

        pusher.close()
    finally:
        pull.close()
        ctx.term()


def test_tts_playback_gate_state_machine_and_failsafe():
    """Verify QUEUED/STARTED -> COMPLETED cooldown, overlapping requests, and crash fail-safe expiry."""
    now = [100.0]
    gate = TTSPlaybackGate(
        endpoint="tcp://127.0.0.1:15578",
        enabled=True,
        cooldown_ms=400.0,
        failsafe_pad_s=1.5,
        clock=lambda: now[0],
    )
    try:
        assert gate.poll() is False

        # 1. Utterance starts -> immediately gated
        gate.handle_event({"request_id": "req1", "status": "STARTED", "duration_s": 2.0})
        assert gate.poll() is True

        # 2. Utterance completes at t=102.0 -> stays gated for 400 ms tail cooldown
        now[0] = 102.0
        gate.handle_event({"request_id": "req1", "status": "COMPLETED", "duration_s": 2.0})
        assert gate.poll() is True
        now[0] = 102.39
        assert gate.poll() is True
        now[0] = 102.41
        assert gate.poll() is False

        # 3. Preempted request overlapped by a critical request -> continuously gated
        now[0] = 200.0
        gate.handle_event({"request_id": "req2", "status": "STARTED", "duration_s": 3.0})
        gate.handle_event({"request_id": "req2", "status": "PREEMPTED", "duration_s": 0.0})
        gate.handle_event({"request_id": "req3", "status": "STARTED", "duration_s": 1.5})
        assert gate.poll() is True

        # 4. TTS crashes mid-speech on req3 (no COMPLETED sent) -> auto-expires at 200 + 1.5 + 1.5 = 203.0
        now[0] = 202.9
        assert gate.poll() is True
        now[0] = 203.05
        assert gate.poll() is False
    finally:
        gate.close()


def test_tts_playback_gate_zeromq_pubsub():
    """Verify live ZeroMQ PUB -> SUB gating over IPC/TCP."""
    test_pub_endpoint = "tcp://127.0.0.1:15579"
    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    pub.bind(test_pub_endpoint)
    now = [10.0]
    gate = TTSPlaybackGate(
        endpoint=test_pub_endpoint,
        enabled=True,
        cooldown_ms=300.0,
        clock=lambda: now[0],
    )
    try:
        # Allow ZMQ SUB subscription handshake to settle
        time.sleep(0.1)

        pub.send_json({"request_id": "zmq1", "status": "STARTED", "duration_s": 1.2})
        deadline = time.time() + 1.0
        while time.time() < deadline and not gate.poll():
            time.sleep(0.01)
        assert gate.poll() is True

        now[0] = 11.2
        pub.send_json({"request_id": "zmq1", "status": "COMPLETED", "duration_s": 1.2})
        time.sleep(0.05)
        assert gate.poll() is True  # inside 300ms cooldown

        now[0] = 11.6
        assert gate.poll() is False
    finally:
        gate.close()
        pub.close()
        ctx.term()


if __name__ == "__main__":
    run_listener()
