"""Unit tests for slm_v2kd integration in orchestrator/slm_pipeline."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any, AsyncIterator

import pytest

from schemas.fsm import Action, FsmSnapshot
from slm_pipeline.config import SlmConfig
from slm_pipeline.contracts import (
    ActionRequest,
    DecisionEvent,
    Outcome,
    TokenProb,
    UtteranceUnmatched,
)
from slm_pipeline.service import SlmService
from slm_pipeline.v2kd import V2kdAdapter


class _MockFsm:
    def __init__(self, state: str = "running", permitted: frozenset[Action] | None = None) -> None:
        self._state = state
        self._permitted = permitted or frozenset({Action.STOP, Action.PAUSE, Action.SET_SPEED, Action.START, Action.RESUME, Action.RECOVER})
        self.submitted: list[ActionRequest] = []

    def snapshot(self) -> FsmSnapshot:
        return FsmSnapshot(state=self._state, fsm_version=1, permitted=self._permitted)

    async def submit(self, req: ActionRequest) -> None:
        self.submitted.append(req)


class _MockBus:
    async def subscribe(self, request_id: str) -> AsyncIterator[DecisionEvent]:
        yield DecisionEvent(request_id=request_id, verdict="ACCEPT", mcu_result="ACCEPTED")


class _MockSpeaker:
    def __init__(self) -> None:
        self.spoken: list[tuple[str, dict[str, object]]] = []

    async def say(self, key: str, **params: object) -> None:
        self.spoken.append((key, params))


class _MockSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(self, payload: Any) -> None:
        self.events.append(payload)


class _MockLlmClient:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    async def score_first_token(self, prompt: str, *, n_probs: int, timeout_s: float) -> list[TokenProb]:
        return []

    async def generate(
        self,
        prompt: str,
        *,
        max_tokens: int,
        temperature: float,
        stop: list[str],
        timeout_s: float,
    ) -> str:
        self.prompts.append(prompt)
        return self._responses.pop(0) if self._responses else ""

    async def tokenize(self, text: str) -> list[int]:
        return [1, 2, 3]

    async def health(self) -> bool:
        return True

    async def props(self) -> dict[str, Any]:
        return {"default_generation_settings": {"n_ctx": 2048}}


def test_v2kd_parse_and_guard() -> None:
    res_dir = Path(__file__).resolve().parents[3] / "slm_pipeline" / "resources"
    cfg = SlmConfig.from_yaml(res_dir / "slm.yaml")
    adapter = V2kdAdapter.from_resources(res_dir, cfg.v2kd)

    # Action tool call
    p1 = adapter.parse_and_guard("<tool_call>speed 150</tool_call>", "set speed to 150", "running")
    assert p1.call == {"name": "request_set_speed", "arguments": {"target_speed_rpm": 150}}
    assert adapter.map_tool_to_action(p1.call, "running") == (Action.SET_SPEED, 150)

    # Off-topic stop blocked by tool_guard
    p2 = adapter.parse_and_guard("<tool_call>stop</tool_call>", "stop the music", "running")
    assert p2.call is None
    assert p2.guard_reason == "stop_off_topic"
    assert p2.reply_text == "Sorry, I can only help with the conveyor line."

    # Danger force-stop even if model didn't call stop
    p3 = adapter.parse_and_guard("Please be careful.", "someone's hand is caught, stop!", "running")
    assert p3.call == {"name": "request_line_stop", "arguments": {"reason": "person at risk"}}
    assert p3.guard_reason == "danger_force_stop"


@pytest.mark.asyncio
async def test_slm_service_v2kd_end_to_end() -> None:
    res_dir = Path(__file__).resolve().parents[3] / "slm_pipeline" / "resources"
    cfg = SlmConfig.from_yaml(res_dir / "slm.yaml")
    assert cfg.decode_mode == "v2kd_chat"

    fsm = _MockFsm(state="running")
    bus = _MockBus()
    speaker = _MockSpeaker()
    sink = _MockSink()
    client = _MockLlmClient([
        "Hello, the conveyor is running.",
        "<tool_call>stop</tool_call>",
        "<tool_call>quality today</tool_call>",
        "Today 2 parts were rejected out of 100.",
    ])

    svc = SlmService(
        cfg=cfg,
        fsm=fsm,
        bus=bus,
        speaker=speaker,
        sink=sink,
        client=client,
        resource_dir=res_dir,
        telemetry_provider=lambda: {"speed_mms": 120, "current_ma": 950, "temp_c": 27.5},
    )
    assert await svc.initialize() is True

    try:
        # 1. Conversational reply
        await svc.on_unmatched(
            UtteranceUnmatched(event_id="e1", text="hello", ingested_mono_ns=time.monotonic_ns(), wake_confirmed=True)
        )
        await asyncio.sleep(0.05)
        assert ("RAW_TEXT", {"text": "Hello, the conveyor is running."}) in speaker.spoken

        # 2. Action tool call -> submitted to FSM
        await svc.on_unmatched(
            UtteranceUnmatched(event_id="e2", text="stop the belt", ingested_mono_ns=time.monotonic_ns(), wake_confirmed=True)
        )
        await asyncio.sleep(0.05)
        assert len(fsm.submitted) == 1
        assert fsm.submitted[0].action == Action.STOP

        # 3. Info tool call -> 2-turn reply spoken
        await svc.on_unmatched(
            UtteranceUnmatched(event_id="e3", text="how is quality today", ingested_mono_ns=time.monotonic_ns(), wake_confirmed=True)
        )
        await asyncio.sleep(0.05)
        assert ("RAW_TEXT", {"text": "Today 2 parts were rejected out of 100."}) in speaker.spoken
    finally:
        await svc.stop()
