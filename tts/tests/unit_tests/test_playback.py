"""Unit tests for TTS schemas, prompt cache, and AudioQueueManager playback."""

import json
import os
import sys
import threading
import time

import numpy as np
import pytest
from pydantic import ValidationError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from audio_playback.player import AudioPlayer
from audio_playback.queue_manager import AudioQueueManager
from schemas import PriorityEnum, TTSRequest, TTSStatusEnum, TTSStatusEvent
from tts_engine.prompt_cache import PromptCache, normalize_text


def _create_dummy_audio(duration_s: float, sample_rate: int = 16000) -> np.ndarray:
    return np.zeros(int(duration_s * sample_rate), dtype=np.int16)


# ---------------------------------------------------------------------------
# TTS Schemas
# ---------------------------------------------------------------------------


def test_priority_enum_values() -> None:
    assert PriorityEnum.CRITICAL == 0
    assert PriorityEnum.HIGH == 1
    assert PriorityEnum.NORMAL == 2
    assert PriorityEnum.LOW == 3
    assert PriorityEnum.CRITICAL < PriorityEnum.NORMAL


def test_tts_request_valid() -> None:
    req = TTSRequest(
        request_id="test_001",
        text="Conveyor started",
        priority=PriorityEnum.HIGH,
        preempt=True,
    )
    assert req.request_id == "test_001"
    assert req.text == "Conveyor started"
    assert req.priority == PriorityEnum.HIGH
    assert req.preempt is True
    assert req.use_cache_only is False
    assert req.timestamp > 0.0


def test_tts_request_defaults() -> None:
    req = TTSRequest(request_id="test_002", text="Status normal")
    assert req.priority == PriorityEnum.NORMAL
    assert req.preempt is False
    assert req.use_cache_only is False


def test_tts_request_empty_text_fails() -> None:
    with pytest.raises(ValidationError):
        TTSRequest(request_id="test_003", text="")


def test_tts_request_serialization_roundtrip() -> None:
    original = TTSRequest(
        request_id="req_123",
        text="Board jam on rail 2",
        priority=PriorityEnum.CRITICAL,
        preempt=True,
    )
    dumped = original.model_dump()
    restored = TTSRequest.model_validate(json.loads(json.dumps(dumped)))

    assert restored.request_id == original.request_id
    assert restored.text == original.text
    assert restored.priority == original.priority
    assert restored.preempt == original.preempt


def test_tts_status_event() -> None:
    event = TTSStatusEvent(
        request_id="req_999",
        status=TTSStatusEnum.COMPLETED,
        cached=True,
        latency_ms=12.5,
        duration_s=2.34,
        rtf=0.0,
    )
    assert event.source == "container-tts"
    assert event.status == TTSStatusEnum.COMPLETED
    assert event.cached is True
    assert event.latency_ms == 12.5
    assert event.error_msg is None


# ---------------------------------------------------------------------------
# PromptCache
# ---------------------------------------------------------------------------


@pytest.fixture
def populated_cache() -> PromptCache:
    cache = PromptCache()
    dummy_audio = np.ones(16000, dtype=np.int16) * 100
    cache.put("EMERGENCY_STOP", dummy_audio, 16000)
    cache.put("LINE_STARTED", dummy_audio, 16000)
    cache.put("DEFECT_DETECTED", dummy_audio, 16000)
    return cache


def test_normalize_text() -> None:
    assert normalize_text("Emergency Stop!") == "emergency stop"
    assert normalize_text("  Conveyor   belt  Started... ") == "conveyor belt started"
    assert normalize_text("WARNING: Motor OVERLOAD!!") == "warning motor overload"


def test_prompt_cache_loading(populated_cache: PromptCache) -> None:
    assert len(populated_cache._memory_cache) == 3


def test_prompt_cache_hits(populated_cache: PromptCache) -> None:
    res = populated_cache.get("EMERGENCY_STOP")
    assert res is not None
    audio_data, sample_rate = res
    assert isinstance(audio_data, np.ndarray)
    assert audio_data.dtype == np.int16
    assert sample_rate == 16000
    assert len(audio_data) > 0

    assert populated_cache.get("emergency stop activated. conveyor halted.") is not None

    res3 = populated_cache.get("emergency stop")
    assert res3 is not None
    assert np.array_equal(res[0], res3[0])

    assert populated_cache.get("conveyor started") is not None
    assert populated_cache.get("pcb defect detected") is not None


def test_prompt_cache_miss(populated_cache: PromptCache) -> None:
    res = populated_cache.get("The current motor winding temperature is 42 degrees Celsius.")
    assert res is None


# ---------------------------------------------------------------------------
# AudioQueueManager
# ---------------------------------------------------------------------------


def test_priority_ordering() -> None:
    player = AudioPlayer(headless=True)
    events: list[TTSStatusEvent] = []
    mgr = AudioQueueManager(player=player, status_callback=events.append)

    req_normal = TTSRequest(request_id="req_norm", text="Normal text", priority=PriorityEnum.NORMAL)
    req_critical = TTSRequest(
        request_id="req_crit", text="Critical alarm", priority=PriorityEnum.CRITICAL
    )
    req_high = TTSRequest(request_id="req_high", text="High priority", priority=PriorityEnum.HIGH)

    mgr.enqueue(req_normal, _create_dummy_audio(0.1), 16000, cached=True)
    mgr.enqueue(req_critical, _create_dummy_audio(0.1), 16000, cached=True)
    mgr.enqueue(req_high, _create_dummy_audio(0.1), 16000, cached=True)

    item1 = mgr._queue.get_nowait()
    assert item1[2] == "req_crit"

    item2 = mgr._queue.get_nowait()
    assert item2[2] == "req_high"

    assert mgr._queue.empty()


def test_playback_lifecycle_events() -> None:
    player = AudioPlayer(headless=True)
    events: list[TTSStatusEvent] = []
    mgr = AudioQueueManager(player=player, status_callback=events.append)
    mgr.start()

    req = TTSRequest(request_id="req_life", text="Short beep", priority=PriorityEnum.NORMAL)
    mgr.enqueue(req, _create_dummy_audio(0.1), 16000, cached=True)

    time.sleep(0.3)
    mgr.stop()

    statuses = [e.status for e in events if e.request_id == "req_life"]
    assert TTSStatusEnum.QUEUED in statuses
    assert TTSStatusEnum.STARTED in statuses
    assert TTSStatusEnum.COMPLETED in statuses


def test_playback_start_callback_receives_active_pcm() -> None:
    callback_called = threading.Event()
    captured: list[tuple[str, np.ndarray, int, bool]] = []

    def on_playback_start(
        request_id: str, audio_data: np.ndarray, sample_rate: int, preempt: bool
    ) -> None:
        captured.append((request_id, audio_data, sample_rate, preempt))
        callback_called.set()

    manager = AudioQueueManager(
        player=AudioPlayer(headless=True),
        playback_start_callback=on_playback_start,
    )
    manager.start()
    audio_data = _create_dummy_audio(0.1)
    request = TTSRequest(
        request_id="browser_audio",
        text="Browser audio",
        priority=PriorityEnum.CRITICAL,
        preempt=True,
    )
    manager.enqueue(request, audio_data, 16000, cached=False)

    assert callback_called.wait(timeout=1.0)
    manager.stop()
    assert len(captured) == 1
    assert captured[0][0] == "browser_audio"
    assert captured[0][1] is audio_data
    assert captured[0][2:] == (16000, True)


def test_emergency_preemption() -> None:
    player = AudioPlayer(headless=True)
    events: list[TTSStatusEvent] = []
    mgr = AudioQueueManager(player=player, status_callback=events.append)
    mgr.start()

    req_long = TTSRequest(
        request_id="req_long", text="Very long speech...", priority=PriorityEnum.LOW
    )
    mgr.enqueue(req_long, _create_dummy_audio(2.0), 16000, cached=False)

    time.sleep(0.1)
    assert mgr._active_request_id == "req_long"

    req_estop = TTSRequest(
        request_id="req_estop",
        text="Emergency stop!",
        priority=PriorityEnum.CRITICAL,
        preempt=True,
    )
    mgr.enqueue(req_estop, _create_dummy_audio(0.1), 16000, cached=True)

    time.sleep(0.3)
    mgr.stop()

    long_statuses = [e.status for e in events if e.request_id == "req_long"]
    estop_statuses = [e.status for e in events if e.request_id == "req_estop"]

    assert TTSStatusEnum.PREEMPTED in long_statuses
    assert TTSStatusEnum.COMPLETED in estop_statuses
