"""Unit tests for TelemetryRingBuffer."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

_ORCH_DIR = str(Path(__file__).resolve().parents[2])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from constants.zmq_topics import TOPIC_CV_FRAME, TOPIC_SENSOR_SNAPSHOT
from contracts import SubmitOutcome
from schemas.events import (
    CVFramePayload,
    EventEnvelope,
    EventSource,
    SensorSnapshotPayload,
)
from telemetry_ring.ring_buffer import TelemetryRingBuffer


def _epoch(offset: float = 0.0) -> float:
    return 1_700_000_000.0 + offset


def _make_cv_event(
    *, sequence: int = 0, confidence: float = 0.9, event_time: float | None = None
) -> EventEnvelope:
    return EventEnvelope.create(
        payload=CVFramePayload(
            camera_id="cam0",
            detected_objects=["carton"],
            confidence=confidence,
            jam_suspected=False,
        ),
        source=EventSource.CV,
        topic=TOPIC_CV_FRAME,
        sequence=sequence,
        event_time=event_time,
    )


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


class _FakePersistence:
    def __init__(
        self,
        *,
        outcomes: list[SubmitOutcome] | None = None,
        default: SubmitOutcome = SubmitOutcome.QUEUED,
        error: Exception | None = None,
    ) -> None:
        self.events: list[EventEnvelope] = []
        self.outcomes = list(outcomes or [])
        self.default = default
        self.error = error

    async def submit(self, event: EventEnvelope) -> SubmitOutcome:
        if self.error is not None:
            raise self.error
        self.events.append(event)
        if self.outcomes:
            return self.outcomes.pop(0)
        return self.default


@pytest.mark.asyncio
async def test_capacity_eviction_and_stats() -> None:
    buffer = TelemetryRingBuffer(capacity=3)
    for index in range(5):
        await buffer.push(_make_sensor_event(sequence=index, event_time=_epoch(index)))

    stats = await buffer.stats()
    assert stats.size == 3
    assert stats.total_pushed == 5
    assert stats.evicted == 2
    assert stats.oldest_event_time == _epoch(2)
    assert stats.newest_event_time == _epoch(4)

    snapshot = await buffer.snapshot()
    assert [event.sequence for event in snapshot] == [2, 3, 4]


@pytest.mark.asyncio
async def test_get_latest_and_snapshot_ordering() -> None:
    buffer = TelemetryRingBuffer(capacity=10)
    for index in range(5):
        await buffer.push(_make_sensor_event(sequence=index, event_time=_epoch(index)))

    latest = await buffer.get_latest(2)
    assert [event.sequence for event in latest] == [3, 4]

    limited = await buffer.snapshot(3)
    assert [event.sequence for event in limited] == [2, 3, 4]

    assert await buffer.get_latest(0) == []
    assert await buffer.get_latest(-5) == []
    assert await buffer.snapshot(0) == []


@pytest.mark.asyncio
async def test_concurrent_pushes_do_not_lose_accepted_events() -> None:
    buffer = TelemetryRingBuffer(capacity=1000)

    async def push(index: int) -> None:
        await buffer.push(_make_cv_event(sequence=index, event_time=_epoch(index)))

    await asyncio.gather(*(push(index) for index in range(200)))
    stats = await buffer.stats()
    assert stats.size == 200
    assert stats.total_pushed == 200
    assert stats.evicted == 0


@pytest.mark.asyncio
async def test_persistence_outcomes_are_counted() -> None:
    persistence = _FakePersistence(
        outcomes=[
            SubmitOutcome.QUEUED,
            SubmitOutcome.FILTERED,
            SubmitOutcome.DROPPED,
            SubmitOutcome.STOPPED,
        ]
    )
    buffer = TelemetryRingBuffer(capacity=10, persistence=persistence)
    for index in range(4):
        await buffer.push(_make_sensor_event(sequence=index))

    stats = await buffer.stats()
    assert stats.persistence_queued == 1
    assert stats.persistence_filtered == 1
    assert stats.persistence_dropped == 2
    assert len(persistence.events) == 4


@pytest.mark.asyncio
async def test_persistence_exception_does_not_drop_event() -> None:
    persistence = _FakePersistence(error=RuntimeError("db unavailable"))
    buffer = TelemetryRingBuffer(capacity=10, persistence=persistence)
    await buffer.push(_make_sensor_event())

    stats = await buffer.stats()
    assert stats.size == 1
    assert stats.persistence_errors == 1
    assert stats.persistence_queued == 0


@pytest.mark.asyncio
async def test_clear_keeps_cumulative_counters() -> None:
    buffer = TelemetryRingBuffer(capacity=2)
    await buffer.push(_make_sensor_event(sequence=0))
    await buffer.push(_make_sensor_event(sequence=1))
    await buffer.clear()

    stats = await buffer.stats()
    assert stats.size == 0
    assert stats.total_pushed == 2
    assert await buffer.snapshot() == []


@pytest.mark.asyncio
async def test_rejects_non_envelope_and_bad_capacity() -> None:
    with pytest.raises(ValueError):
        TelemetryRingBuffer(capacity=0)

    buffer = TelemetryRingBuffer()
    with pytest.raises(TypeError):
        await buffer.push({"not": "an envelope"})  # type: ignore[arg-type]
