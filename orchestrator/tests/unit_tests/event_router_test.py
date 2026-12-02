"""Unit tests for EventRouter and canonical event/wire schemas."""

from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import zmq
from pydantic import ValidationError

_ORCH_DIR = str(Path(__file__).resolve().parents[2])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from constants.zmq_topics import (
    TOPIC_SENSOR_SNAPSHOT,
    RouterEndpoints,
    TTSEndpoints,
)
from event_router.event_router import EventRouter
from schemas.events import (
    CVFramePayload,
    CVFrameWire,
    EventEnvelope,
    EventSource,
    EventType,
    IntentPayload,
    SensorSnapshotPayload,
    UICommandPayload,
)

CV_WIRE = {
    "timestamp": 900.0,
    "camera_id": "cam0",
    "detected_objects": ["carton", "jam"],
    "confidence": 0.93,
    "jam_suspected": True,
}
SENSOR_WIRE = {
    "timestamp_ms": 900_500,
    "motor_current_amp": 1.84,
    "infrared_temp_celsius": 41.2,
    "conveyor_speed_mms": 320.0,
    "optical_curtain_clear": True,
    "estop_circuit_closed": True,
}
INTENT_WIRE = {
    "timestamp": 901.0,
    "transcript": "clear jam and resume",
    "intent": "clear_jam",
    "confidence": 0.88,
}
UI_WIRE = {"action": "pause", "parameters": {"source": "test-ui"}}


class _FakeSink:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[EventEnvelope] = []
        self.fail = fail

    async def push(self, event: EventEnvelope) -> None:
        if self.fail:
            raise RuntimeError("simulated sink failure")
        self.events.append(event)


def _make_sensor_event(
    *, sequence: int = 0, event_time: float | None = None, current: float = 1.5
) -> EventEnvelope:
    return EventEnvelope.create(
        payload=SensorSnapshotPayload(
            motor_current_amp=current,
            infrared_temp_celsius=42.0,
            conveyor_speed_mms=320.0,
            optical_curtain_clear=True,
            estop_circuit_closed=True,
            sensor_timestamp_ms=1_700_000_000_000,
        ),
        source=EventSource.SENSOR,
        topic=TOPIC_SENSOR_SNAPSHOT,
        sequence=sequence,
        event_time=event_time,
    )


async def _wait_until(
    predicate: Callable[[], bool | Any],
    *,
    timeout: float = 3.0,
    interval: float = 0.01,
    message: str = "condition not met before timeout",
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(interval)
    raise AssertionError(message)


def _router_test_endpoints(tmp_path: Path) -> RouterEndpoints:
    if os.name != "nt":
        return RouterEndpoints.default(tmp_path / "ipc")

    def _free_tcp_endpoint() -> str:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return f"tcp://127.0.0.1:{sock.getsockname()[1]}"

    return RouterEndpoints(
        cv_sub=_free_tcp_endpoint(),
        sensor_sub=_free_tcp_endpoint(),
        stt_pull=_free_tcp_endpoint(),
        ui_pull=_free_tcp_endpoint(),
    )


# ---------------------------------------------------------------------------
# EventEnvelope & wire schema validation tests
# ---------------------------------------------------------------------------


def test_envelope_json_roundtrip() -> None:
    event = _make_sensor_event(event_time=1_700_000_000.0)
    restored = EventEnvelope.model_validate_json(event.model_dump_json())
    assert restored == event
    assert restored.event_type is EventType.SENSOR_SNAPSHOT
    assert restored.source is EventSource.SENSOR
    assert restored.payload.kind == "sensor.snapshot"


def test_event_type_must_match_payload_kind() -> None:
    with pytest.raises(ValidationError, match="does not match"):
        EventEnvelope(
            event_id="abc",
            event_type=EventType.CV_FRAME,
            source=EventSource.CV,
            topic="cv.frame",
            sequence=0,
            event_time=1_700_000_000.0,
            ingested_at=1_700_000_000.0,
            payload=IntentPayload(transcript="x", intent="y", confidence=0.5),
        )


def test_confidence_bounds_are_enforced() -> None:
    with pytest.raises(ValidationError):
        CVFramePayload(confidence=1.5)
    with pytest.raises(ValidationError):
        IntentPayload(transcript="x", intent="y", confidence=-0.1)


def test_frozen_envelope_rejects_mutation() -> None:
    event = _make_sensor_event()
    with pytest.raises(ValidationError):
        event.sequence = 99  # type: ignore[misc]


def test_canonical_envelope_rejects_unknown_fields() -> None:
    event = _make_sensor_event()
    data = event.model_dump(mode="json")
    data["unexpected"] = True
    with pytest.raises(ValidationError):
        EventEnvelope.model_validate(data)


def test_wire_model_ignores_unknown_fields() -> None:
    wire = CVFrameWire.model_validate(
        {
            "confidence": 0.8,
            "detected_objects": ["carton"],
            "future_field": "ignored",
        }
    )
    assert wire.confidence == 0.8
    assert wire.camera_id == "cam0"


def test_non_finite_and_non_positive_times_are_rejected() -> None:
    with pytest.raises(ValidationError):
        CVFrameWire(timestamp=math.nan, confidence=0.5)
    with pytest.raises(ValidationError):
        EventEnvelope.create(
            payload=SensorSnapshotPayload(
                motor_current_amp=1.0,
                infrared_temp_celsius=40.0,
                conveyor_speed_mms=100.0,
                optical_curtain_clear=True,
                estop_circuit_closed=True,
            ),
            source=EventSource.SENSOR,
            topic="sensor.snapshot",
            sequence=0,
            event_time=-1.0,
        )


def test_unknown_payload_kind_is_rejected() -> None:
    with pytest.raises(ValidationError):
        EventEnvelope.model_validate(
            {
                "event_id": "abc",
                "event_type": "sensor.snapshot",
                "source": "sensor",
                "topic": "sensor.snapshot",
                "sequence": 0,
                "event_time": 1_700_000_000.0,
                "ingested_at": 1_700_000_000.0,
                "payload": {"kind": "not.a.kind"},
            }
        )


def test_ui_parameters_reject_non_finite_numbers() -> None:
    with pytest.raises(ValidationError):
        UICommandPayload(action="pause", parameters={"threshold": math.nan})


# ---------------------------------------------------------------------------
# EventRouter tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_normalization_and_sequences() -> None:
    sink = _FakeSink()
    router = EventRouter(sink, clock=lambda: 1000.0)

    cv = await router.handle_event("cv.frame", CV_WIRE)
    assert cv is not None
    assert cv.event_type is EventType.CV_FRAME
    assert cv.source is EventSource.CV
    assert cv.topic == "cv.frame"
    assert cv.sequence == 0
    assert cv.event_time == 900.0
    assert cv.ingested_at == 1000.0
    assert cv.payload.kind == "cv.frame"

    cv_again = await router.handle_event("cv.frame", CV_WIRE)
    assert cv_again is not None and cv_again.sequence == 1

    sensor = await router.handle_event("sensor.snapshot", SENSOR_WIRE)
    assert sensor is not None
    assert sensor.source is EventSource.SENSOR
    assert sensor.sequence == 0
    assert sensor.event_time == 900.5
    assert sensor.payload.motor_current_amp == 1.84  # type: ignore[union-attr]

    intent = await router.handle_event("stt.intent", json.dumps(INTENT_WIRE).encode())
    assert intent is not None
    assert intent.event_type is EventType.STT_INTENT
    assert intent.payload.intent == "clear_jam"  # type: ignore[union-attr]

    ui = await router.handle_event("ui.command", UI_WIRE)
    assert ui is not None
    assert ui.event_type is EventType.UI_COMMAND
    assert ui.payload.action == "pause"  # type: ignore[union-attr]

    assert len(sink.events) == 5
    stats = router.stats()
    assert stats.received == 5
    assert stats.emitted == 5
    assert stats.invalid == 0


@pytest.mark.asyncio
async def test_timestamp_fallback_uses_clock() -> None:
    sink = _FakeSink()
    router = EventRouter(sink, clock=lambda: 1234.5)
    event = await router.handle_event(
        "cv.frame",
        {"detected_objects": ["carton"], "confidence": 0.7},
    )
    assert event is not None
    assert event.event_time == 1234.5
    assert event.ingested_at == 1234.5


@pytest.mark.asyncio
async def test_invalid_inputs_are_counted_not_raised() -> None:
    sink = _FakeSink()
    router = EventRouter(sink, max_message_bytes=64)

    assert await router.handle_event("cv.frame", b"{not json") is None
    assert await router.handle_event("unknown.topic", CV_WIRE) is None
    assert (
        await router.handle_event("cv.frame", {"detected_objects": [], "confidence": 2.0}) is None
    )
    assert await router.handle_event("cv.frame", b"x" * 100) is None
    assert await router.handle_event("cv.frame", ["not", "an", "object"]) is None
    assert sink.events == []

    stats = router.stats()
    assert stats.invalid >= 3
    assert stats.unknown_topic == 1
    assert stats.oversized == 1
    assert stats.emitted == 0


@pytest.mark.asyncio
async def test_handlers_run_and_failures_are_isolated() -> None:
    sink = _FakeSink()
    router = EventRouter(sink)
    called: list[str] = []

    async def good_handler(event: EventEnvelope) -> None:
        called.append(event.event_id)

    async def bad_handler(event: EventEnvelope) -> None:
        raise RuntimeError("handler boom")

    router.register_handler("sensor.", good_handler)
    router.register_handler("sensor.", bad_handler)
    router.register_handler("cv.", good_handler)

    event = await router.handle_event("sensor.snapshot", SENSOR_WIRE)
    assert event is not None
    assert called == [event.event_id]
    assert len(sink.events) == 1
    assert router.stats().handler_errors == 1


@pytest.mark.asyncio
async def test_sink_failure_is_isolated_and_prevents_emit() -> None:
    sink = _FakeSink(fail=True)
    router = EventRouter(sink)
    called: list[str] = []

    async def handler(event: EventEnvelope) -> None:
        called.append(event.event_id)

    router.register_handler("", handler)
    assert await router.handle_event("sensor.snapshot", SENSOR_WIRE) is None
    stats = router.stats()
    assert stats.sink_errors == 1
    assert stats.emitted == 0
    assert called == []


@pytest.mark.asyncio
async def test_start_and_stop_are_idempotent(tmp_path: Path) -> None:
    endpoints = _router_test_endpoints(tmp_path)
    router = EventRouter(_FakeSink(), endpoints=endpoints)
    await router.start()
    await router.start()
    await router.stop()
    await router.stop()
    assert router.stats().emitted == 0


def test_windows_defaults_use_loopback_tcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("constants.zmq_topics.os.name", "nt")

    assert RouterEndpoints.default() == RouterEndpoints(
        cv_sub="tcp://127.0.0.1:5558",
        sensor_sub="tcp://127.0.0.1:5559",
        stt_pull="tcp://127.0.0.1:5555",
        ui_pull="tcp://127.0.0.1:5561",
    )
    assert TTSEndpoints.default() == TTSEndpoints(
        tts_pull="tcp://127.0.0.1:5556",
        tts_status_pub="tcp://127.0.0.1:5557",
    )


@pytest.mark.asyncio
async def test_router_can_restart_after_stop(tmp_path: Path) -> None:
    endpoints = _router_test_endpoints(tmp_path)
    router = EventRouter(_FakeSink(), endpoints=endpoints)
    await router.start()
    await router.stop()
    await router.start()
    await router.stop()


@pytest.mark.asyncio
async def test_zmq_ingress_for_all_protocols(tmp_path: Path) -> None:
    endpoints = _router_test_endpoints(tmp_path)
    sink = _FakeSink()
    router = EventRouter(sink, endpoints=endpoints)
    await router.start()

    context = zmq.Context()
    cv_pub = context.socket(zmq.PUB)
    sensor_pub = context.socket(zmq.PUB)
    stt_push = context.socket(zmq.PUSH)
    ui_push = context.socket(zmq.PUSH)
    for sock in (cv_pub, sensor_pub, stt_push, ui_push):
        sock.setsockopt(zmq.LINGER, 0)

    try:
        cv_pub.bind(endpoints.cv_sub)
        sensor_pub.bind(endpoints.sensor_sub)
        stt_push.connect(endpoints.stt_pull)
        ui_push.connect(endpoints.ui_pull)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not any(event.topic == "cv.frame" for event in sink.events):
                cv_pub.send_multipart([b"cv.frame", json.dumps(CV_WIRE).encode("utf-8")])
            if not any(event.topic == "sensor.snapshot" for event in sink.events):
                sensor_pub.send_multipart(
                    [b"sensor.snapshot", json.dumps(SENSOR_WIRE).encode("utf-8")]
                )
            if any(event.topic == "cv.frame" for event in sink.events) and any(
                event.topic == "sensor.snapshot" for event in sink.events
            ):
                break
            await asyncio.sleep(0.05)

        stt_push.send_multipart([b"stt.intent", json.dumps(INTENT_WIRE).encode("utf-8")])
        ui_push.send_multipart([b"ui.command", json.dumps(UI_WIRE).encode("utf-8")])

        await _wait_until(
            lambda: (
                {"cv.frame", "sensor.snapshot", "stt.intent", "ui.command"}
                <= {event.topic for event in sink.events}
            ),
            timeout=3.0,
            message="not all protocol messages reached the router",
        )
    finally:
        for sock in (cv_pub, sensor_pub, stt_push, ui_push):
            sock.close(linger=0)
        context.term()
        await router.stop()

    assert router.stats().emitted >= 4
    assert router.stats().invalid == 0


@pytest.mark.asyncio
async def test_listener_survives_invalid_message(tmp_path: Path) -> None:
    endpoints = _router_test_endpoints(tmp_path)
    sink = _FakeSink()
    router = EventRouter(sink, endpoints=endpoints)
    await router.start()

    context = zmq.Context()
    stt_push = context.socket(zmq.PUSH)
    stt_push.setsockopt(zmq.LINGER, 0)
    try:
        stt_push.connect(endpoints.stt_pull)
        stt_push.send_multipart([b"stt.intent", b"{bad json"])
        await _wait_until(
            lambda: router.stats().invalid == 1,
            timeout=2.0,
            message="invalid message was not counted",
        )

        stt_push.send_multipart([b"stt.intent", json.dumps(INTENT_WIRE).encode("utf-8")])
        await _wait_until(
            lambda: len(sink.events) == 1,
            timeout=2.0,
            message="listener did not recover after an invalid message",
        )
    finally:
        stt_push.close(linger=0)
        context.term()
        await router.stop()


@pytest.mark.asyncio
async def test_ipc_path_length_is_rejected(tmp_path: Path) -> None:
    endpoints = RouterEndpoints.default(tmp_path / ("x" * 80))
    router = EventRouter(_FakeSink(), endpoints=endpoints)
    try:
        with pytest.raises(RuntimeError, match="too long"):
            await router.start()
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_second_router_requires_exclusive_lock(tmp_path: Path) -> None:
    endpoints = _router_test_endpoints(tmp_path)
    first = EventRouter(_FakeSink(), endpoints=endpoints)
    second = EventRouter(_FakeSink(), endpoints=endpoints)
    await first.start()
    try:
        with pytest.raises(RuntimeError, match="already running|Unable to bind router endpoint"):
            await second.start()
    finally:
        await second.stop()
        await first.stop()
