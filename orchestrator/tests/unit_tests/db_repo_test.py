"""Unit tests for Database, TelemetryRepository, and HalfSyncHalfAsyncPersistenceWorker."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

_ORCH_DIR = str(Path(__file__).resolve().parents[2])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from constants.zmq_topics import (
    TOPIC_CV_FRAME,
    TOPIC_SENSOR_SNAPSHOT,
    TOPIC_STT_INTENT,
    TOPIC_UI_COMMAND,
)
from contracts import SubmitOutcome
from db_client.database import SCHEMA_VERSION, Database
from db_client.repository import (
    HalfSyncHalfAsyncPersistenceWorker,
    TelemetryRepository,
)
from schemas.events import (
    CVFramePayload,
    EventEnvelope,
    EventSource,
    EventType,
    IntentPayload,
    SensorSnapshotPayload,
    UICommandPayload,
)
from schemas.telemetry import RetentionPolicy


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


def _make_intent_event(*, sequence: int = 0, event_time: float | None = None) -> EventEnvelope:
    return EventEnvelope.create(
        payload=IntentPayload(
            transcript="resume the line",
            intent="resume",
            confidence=0.91,
        ),
        source=EventSource.STT,
        topic=TOPIC_STT_INTENT,
        sequence=sequence,
        event_time=event_time,
    )


def _make_ui_event(*, sequence: int = 0, event_time: float | None = None) -> EventEnvelope:
    return EventEnvelope.create(
        payload=UICommandPayload(action="pause", parameters={"source": "test"}),
        source=EventSource.UI,
        topic=TOPIC_UI_COMMAND,
        sequence=sequence,
        event_time=event_time,
    )


class _FakeRepository:
    """Duck-typed repository for worker tests (no SQLite)."""

    def __init__(
        self,
        *,
        fail_times: int = 0,
        prune_result: int = 0,
        free_bytes_value: int | None = None,
    ) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.events: list[EventEnvelope] = []
        self.prune_calls: list[dict[str, Any]] = []
        self.prune_result = prune_result
        self.free_bytes_value = free_bytes_value

    def free_bytes(self) -> int | None:
        return self.free_bytes_value

    async def bulk_insert(self, events: list[EventEnvelope]) -> int:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("simulated SQLite failure")
        self.events.extend(events)
        return len(events)

    async def prune(
        self,
        *,
        max_rows: int | None = None,
        max_age_seconds: float | None = None,
        now: float | None = None,
    ) -> int:
        self.prune_calls.append(
            {
                "max_rows": max_rows,
                "max_age_seconds": max_age_seconds,
                "now": now,
            }
        )
        return self.prune_result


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


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest_asyncio.fixture
async def repository(db_path: Path) -> AsyncIterator[TelemetryRepository]:
    database = Database(db_path)
    repo = TelemetryRepository(database)
    await repo.initialize()
    try:
        yield repo
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_wal_mode_schema_version_and_health(db_path: Path) -> None:
    database = Database(db_path)
    await database.connect()
    try:
        cursor = await database.connection.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None and str(row[0]).lower() == "wal"

        cursor = await database.connection.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        await cursor.close()
        assert row is not None and int(row[0]) == SCHEMA_VERSION

        assert await database.health_check() is True
    finally:
        await database.close()
        await database.close()


@pytest.mark.asyncio
async def test_wear_pragmas_and_source_index_removed(db_path: Path) -> None:
    database = Database(db_path, journal_size_limit_bytes=123_456)
    await database.connect()
    try:
        cursor = await database.connection.execute("PRAGMA temp_store")
        assert (await cursor.fetchone())[0] == 2
        await cursor.close()
        cursor = await database.connection.execute("PRAGMA secure_delete")
        assert (await cursor.fetchone())[0] == 0
        await cursor.close()
        cursor = await database.connection.execute("PRAGMA auto_vacuum")
        assert (await cursor.fetchone())[0] == 0
        await cursor.close()
        cursor = await database.connection.execute("PRAGMA journal_size_limit")
        assert (await cursor.fetchone())[0] == 123_456
        await cursor.close()

        cursor = await database.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
            ("ix_events_source_time",),
        )
        assert await cursor.fetchone() is None
        await cursor.close()
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_v1_database_migrates_and_drops_source_index(db_path: Path) -> None:
    database = Database(db_path)
    await database.connect()
    await database.connection.execute(
        "CREATE INDEX ix_events_source_time ON telemetry_events(source, event_time)"
    )
    await database.connection.execute("PRAGMA user_version=0")
    await database.connection.commit()
    await database.close()

    migrated = Database(db_path)
    await migrated.connect()
    try:
        cursor = await migrated.connection.execute("PRAGMA user_version")
        assert int((await cursor.fetchone())[0]) == SCHEMA_VERSION
        await cursor.close()
        cursor = await migrated.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
            ("ix_events_source_time",),
        )
        assert await cursor.fetchone() is None
        await cursor.close()
    finally:
        await migrated.close()


@pytest.mark.asyncio
async def test_bulk_insert_roundtrip(repository: TelemetryRepository) -> None:
    events = [
        _make_sensor_event(sequence=0, event_time=_epoch(0)),
        _make_intent_event(sequence=0, event_time=_epoch(1)),
        _make_ui_event(sequence=0, event_time=_epoch(2)),
    ]
    inserted = await repository.bulk_insert(events)
    assert inserted == 3
    assert await repository.count() == 3

    fetched = await repository.fetch_recent(limit=10)
    assert fetched == events
    assert [event.event_type for event in fetched] == [
        EventType.SENSOR_SNAPSHOT,
        EventType.STT_INTENT,
        EventType.UI_COMMAND,
    ]


@pytest.mark.asyncio
async def test_duplicate_event_id_is_ignored(repository: TelemetryRepository) -> None:
    event = _make_sensor_event(event_time=_epoch(0))
    assert await repository.bulk_insert([event]) == 1
    assert await repository.bulk_insert([event]) == 0
    assert await repository.count() == 1


@pytest.mark.asyncio
async def test_empty_batch_insert(repository: TelemetryRepository) -> None:
    assert await repository.bulk_insert([]) == 0
    assert await repository.count() == 0


@pytest.mark.asyncio
async def test_fetch_recent_filters_and_ordering(repository: TelemetryRepository) -> None:
    events = [
        _make_sensor_event(sequence=0, event_time=_epoch(0)),
        _make_intent_event(sequence=0, event_time=_epoch(1)),
        _make_sensor_event(sequence=1, event_time=_epoch(2)),
        _make_ui_event(sequence=0, event_time=_epoch(3)),
    ]
    await repository.bulk_insert(events)

    sensors = await repository.fetch_recent(limit=10, event_type=EventType.SENSOR_SNAPSHOT)
    assert [event.sequence for event in sensors] == [0, 1]

    intents = await repository.fetch_recent(limit=10, source=EventSource.STT)
    assert len(intents) == 1
    assert intents[0].event_type is EventType.STT_INTENT

    assert await repository.fetch_recent(limit=10, source=EventSource.CV) == []
    assert await repository.fetch_recent(limit=10, source=EventSource.SYSTEM) == []
    assert (
        await repository.fetch_recent(
            limit=10,
            source=EventSource.STT,
            event_type=EventType.UI_COMMAND,
        )
        == []
    )

    windowed = await repository.fetch_recent(limit=10, since=_epoch(1), until=_epoch(2))
    assert [event.event_time for event in windowed] == [_epoch(1), _epoch(2)]

    assert await repository.fetch_recent(limit=0) == []
    assert await repository.fetch_recent(limit=2) == events[-2:]


@pytest.mark.asyncio
async def test_prune_by_max_rows(repository: TelemetryRepository) -> None:
    for index in range(5):
        await repository.bulk_insert([_make_sensor_event(sequence=index, event_time=_epoch(index))])

    deleted = await repository.prune(max_rows=2)
    assert deleted == 3
    assert await repository.count() == 2
    remaining = await repository.fetch_recent(limit=10)
    assert [event.sequence for event in remaining] == [3, 4]


@pytest.mark.asyncio
async def test_prune_keeps_all_rows_when_under_limit(repository: TelemetryRepository) -> None:
    for index in range(3):
        await repository.bulk_insert([_make_sensor_event(sequence=index, event_time=_epoch(index))])

    assert await repository.prune(max_rows=10) == 0
    assert await repository.count() == 3


@pytest.mark.asyncio
async def test_prune_by_age(db_path: Path) -> None:
    database = Database(db_path)
    repo = TelemetryRepository(database)
    await repo.initialize()
    try:
        await repo.bulk_insert(
            [
                _make_sensor_event(sequence=10, event_time=_epoch(0)),
                _make_sensor_event(sequence=11, event_time=_epoch(20)),
            ]
        )
        deleted = await repo.prune(max_age_seconds=10, now=_epoch(20))
        assert deleted == 1
        remaining = await repo.fetch_recent(limit=10)
        assert [event.sequence for event in remaining] == [11]
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_prune_validation(repository: TelemetryRepository) -> None:
    assert await repository.prune() == 0
    with pytest.raises(ValueError):
        await repository.prune(max_rows=0)
    with pytest.raises(ValueError):
        await repository.prune(max_age_seconds=-1)


@pytest.mark.asyncio
async def test_newer_schema_version_is_refused(db_path: Path) -> None:
    database = Database(db_path)
    await database.connect()
    await database.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    await database.connection.commit()
    await database.close()

    newer = Database(db_path)
    with pytest.raises(RuntimeError, match="newer than supported"):
        await newer.connect()


@pytest.mark.asyncio
async def test_worker_flushes_by_batch_size() -> None:
    fake = _FakeRepository()
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake, batch_size=5, flush_interval=10.0, retry_backoff=0.01
    )
    await worker.start()
    try:
        for index in range(5):
            assert await worker.submit(_make_sensor_event(sequence=index)) is SubmitOutcome.QUEUED
        await _wait_until(lambda: len(fake.events) == 5)
    finally:
        await worker.stop()

    stats = worker.stats()
    assert stats.batches_flushed >= 1
    assert stats.rows_inserted == 5
    assert stats.running is False


@pytest.mark.asyncio
async def test_worker_flushes_partial_batch_on_interval() -> None:
    fake = _FakeRepository()
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake, batch_size=100, flush_interval=0.05, retry_backoff=0.01
    )
    await worker.start()
    try:
        for index in range(3):
            await worker.submit(_make_sensor_event(sequence=index))
        await _wait_until(lambda: len(fake.events) == 3)
    finally:
        await worker.stop()

    assert worker.stats().batches_flushed >= 1


@pytest.mark.asyncio
async def test_worker_retries_transient_failures() -> None:
    fake = _FakeRepository(fail_times=2)
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake, batch_size=1, flush_interval=10.0, max_retries=3, retry_backoff=0.01
    )
    await worker.start()
    try:
        await worker.submit(_make_sensor_event())
        await _wait_until(lambda: len(fake.events) == 1)
    finally:
        await worker.stop()

    stats = worker.stats()
    assert fake.calls == 3
    assert stats.failed_batches == 0


@pytest.mark.asyncio
async def test_worker_drops_batch_after_retry_exhaustion() -> None:
    fake = _FakeRepository(fail_times=99)
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake, batch_size=1, flush_interval=10.0, max_retries=1, retry_backoff=0.01
    )
    await worker.start()
    try:
        await worker.submit(_make_sensor_event())
        await _wait_until(lambda: worker.stats().failed_batches == 1)
    finally:
        await worker.stop()

    assert fake.events == []
    assert worker.stats().rows_inserted == 0


@pytest.mark.asyncio
async def test_worker_drops_batch_when_disk_is_low() -> None:
    fake = _FakeRepository(free_bytes_value=10)
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake,
        batch_size=1,
        flush_interval=0.05,
        retry_backoff=0.01,
        min_free_bytes=100,
    )
    await worker.start()
    try:
        assert await worker.submit(_make_sensor_event()) is SubmitOutcome.QUEUED
        await _wait_until(lambda: worker.stats().dropped_low_disk == 1)
    finally:
        await worker.stop()

    assert fake.events == []
    assert worker.stats().rows_inserted == 0


@pytest.mark.asyncio
async def test_worker_queue_drops_oldest_under_pressure() -> None:
    fake = _FakeRepository()
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake, queue_capacity=2, batch_size=100, flush_interval=10.0
    )
    await worker.start()
    try:
        for index in range(5):
            await worker.submit(_make_sensor_event(sequence=index))
        before = worker.stats()
        assert before.queued == 5
        assert before.dropped_queue_full == 3
        assert before.queue_size == 2
    finally:
        await worker.stop(drain_timeout=1.0)

    assert [event.sequence for event in fake.events] == [3, 4]


@pytest.mark.asyncio
async def test_worker_filters_event_types() -> None:
    fake = _FakeRepository()
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake,
        batch_size=1,
        flush_interval=0.05,
        persist_event_types=frozenset({EventType.SENSOR_SNAPSHOT}),
    )
    await worker.start()
    try:
        assert await worker.submit(_make_cv_event()) is SubmitOutcome.FILTERED
        assert await worker.submit(_make_sensor_event()) is SubmitOutcome.QUEUED
        await _wait_until(lambda: len(fake.events) == 1)
    finally:
        await worker.stop()

    assert [event.event_type for event in fake.events] == [EventType.SENSOR_SNAPSHOT]
    assert worker.stats().filtered == 1


@pytest.mark.asyncio
async def test_worker_drains_on_shutdown() -> None:
    fake = _FakeRepository()
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake, queue_capacity=100, batch_size=10, flush_interval=10.0
    )
    await worker.start()
    for index in range(25):
        await worker.submit(_make_sensor_event(sequence=index))
    await worker.stop(drain_timeout=2.0)

    assert len(fake.events) == 25
    assert worker.stats().unflushed_on_shutdown == 0


@pytest.mark.asyncio
async def test_worker_rejects_submit_after_stop() -> None:
    worker = HalfSyncHalfAsyncPersistenceWorker(_FakeRepository())
    await worker.start()
    await worker.stop(drain_timeout=1.0)
    assert await worker.submit(_make_sensor_event()) is SubmitOutcome.STOPPED


@pytest.mark.asyncio
async def test_worker_retention_prune_is_called() -> None:
    fake = _FakeRepository(prune_result=2)
    worker = HalfSyncHalfAsyncPersistenceWorker(
        fake,
        batch_size=1,
        flush_interval=0.05,
        retention=RetentionPolicy(max_rows=5, prune_interval_seconds=0.01),
    )
    await worker.start()
    try:
        await worker.submit(_make_sensor_event())
        await _wait_until(lambda: bool(fake.prune_calls))
    finally:
        await worker.stop()

    assert fake.prune_calls[0]["max_rows"] == 5
    assert worker.stats().pruned_rows == 2


@pytest.mark.asyncio
async def test_worker_argument_validation() -> None:
    with pytest.raises(ValueError):
        HalfSyncHalfAsyncPersistenceWorker(_FakeRepository(), queue_capacity=0)
    with pytest.raises(ValueError):
        HalfSyncHalfAsyncPersistenceWorker(_FakeRepository(), batch_size=0)
    with pytest.raises(ValueError):
        HalfSyncHalfAsyncPersistenceWorker(_FakeRepository(), flush_interval=0)
    with pytest.raises(ValueError):
        HalfSyncHalfAsyncPersistenceWorker(_FakeRepository(), max_retries=-1)
    with pytest.raises(ValueError):
        HalfSyncHalfAsyncPersistenceWorker(_FakeRepository(), min_free_bytes=-1)


async def _count_is(repository: TelemetryRepository, expected: int) -> bool:
    return await repository.count() == expected


@pytest.mark.asyncio
async def test_real_repository_with_worker(repository: TelemetryRepository) -> None:
    worker = HalfSyncHalfAsyncPersistenceWorker(
        repository, batch_size=5, flush_interval=0.05, retry_backoff=0.01
    )
    await worker.start()
    try:
        for index in range(5):
            await worker.submit(_make_sensor_event(sequence=index, event_time=_epoch(index)))
        await _wait_until(
            lambda: _count_is(repository, 5),
            message="rows were not flushed",
        )
    finally:
        await worker.stop()
    assert await repository.count() == 5
