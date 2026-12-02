"""Unit tests for SlmAdmission: inbound admission control, dedupe, cancellation, and privacy (U-1, P-5)."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

_ORCH_DIR = str(Path(__file__).resolve().parents[3])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from schemas.fsm import Action
from slm_pipeline.admission import SlmAdmission
from slm_pipeline.config import SlmConfig, SlotConfig, ThresholdConfig
from slm_pipeline.contracts import (
    ActionRequest,
    DecisionEvent,
    FsmSnapshot,
    IntentClass,
    Outcome,
    SlmResult,
    TokenProb,
    UtteranceUnmatched,
)
from slm_pipeline.prompt import PromptBuilder
from slm_pipeline.scorer import LabelScorer, LabelSpec
from slm_pipeline.supervisor import SlmSupervisor
from slm_pipeline.tee import SlmTee
from slm_pipeline.validator import OutputValidator


class _FakeClock:
    def __init__(self, initial_mono_ns: int = 1_000_000_000) -> None:
        self._mono_ns = initial_mono_ns

    def now_mono_ns(self) -> int:
        return self._mono_ns

    def advance_ms(self, ms: float) -> None:
        self._mono_ns += int(ms * 1_000_000)


class _FakeSpeaker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def say(self, key: str, **params: object) -> None:
        self.calls.append((key, params))


class _FakeEventSink:
    def __init__(self) -> None:
        self.events: list[BaseModel] = []

    async def publish(self, payload: BaseModel) -> None:
        self.events.append(payload)


class _FakeFsm:
    def __init__(self, initial_state: str = "IDLE") -> None:
        self.current_state = initial_state
        self.fsm_version = 1
        self.submitted: list[ActionRequest] = []
        self.last_reason: str | None = None

    def snapshot(self) -> FsmSnapshot:
        state_upper = self.current_state.upper()
        permitted: set[Action] = set()
        if state_upper == "IDLE":
            permitted.add(Action.START)
        elif state_upper == "RUNNING":
            permitted.update({Action.STOP, Action.PAUSE, Action.SET_SPEED})
        elif state_upper == "PAUSED":
            permitted.update({Action.RESUME, Action.STOP})
        elif state_upper == "JAMMED":
            permitted.add(Action.RECOVER)
        elif state_upper == "RECOVERING":
            permitted.add(Action.STOP)
        return FsmSnapshot(
            state=state_upper,
            fsm_version=self.fsm_version,
            permitted=frozenset(permitted),
            last_reason=self.last_reason,
        )

    async def submit(self, req: ActionRequest) -> None:
        self.submitted.append(req)


class _FakeDecisionBus:
    def __init__(self) -> None:
        self.events_to_emit: list[DecisionEvent] = []
        self._subscribers: dict[str, list[asyncio.Queue[DecisionEvent]]] = {}

    def queue_event(self, event: DecisionEvent) -> None:
        self.events_to_emit.append(event)
        for q in self._subscribers.get(event.request_id, []):
            q.put_nowait(event)

    async def subscribe(self, request_id: str) -> AsyncIterator[DecisionEvent]:
        q: asyncio.Queue[DecisionEvent] = asyncio.Queue()
        self._subscribers.setdefault(request_id, []).append(q)
        for ev in self.events_to_emit:
            if ev.request_id == request_id:
                q.put_nowait(ev)
        try:
            while True:
                ev = await q.get()
                yield ev
                if ev.verdict in ("ACCEPT", "REJECT", "EXPIRED", "CONFIRMED", "CANCELLED"):
                    return
        finally:
            subs = self._subscribers.get(request_id, [])
            if q in subs:
                subs.remove(q)


class _FakeLlm:
    def __init__(self) -> None:
        self.scored_tokens: list[TokenProb] = [
            TokenProb(token="start", prob=0.92),
            TokenProb(token="resume", prob=0.03),
            TokenProb(token="stop", prob=0.01),
        ]
        self.delay_s: float = 0.0
        self.error_to_raise: Exception | None = None

    async def score_first_token(
        self, prompt: str, *, n_probs: int, timeout_s: float
    ) -> list[TokenProb]:
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if self.error_to_raise:
            raise self.error_to_raise
        return list(self.scored_tokens)

    async def generate(
        self, prompt: str, *, max_tokens: int, temperature: float, stop: list[str], timeout_s: float
    ) -> str:
        return "Operating normally."

    async def tokenize(self, text: str) -> list[int]:
        return [101]

    async def health(self) -> bool:
        return True

    async def props(self) -> dict[str, Any]:
        return {"model": "qwen3-0.5b-gguf"}


@pytest.fixture
def admission_setup() -> tuple[SlmAdmission, _FakeEventSink, _FakeClock, _FakeLlm, _FakeFsm]:
    cfg = SlmConfig.default()
    cfg.enabled = True
    cfg.max_total_ms = 4000.0

    fake_clock = _FakeClock(1_000_000_000)
    fake_fsm = _FakeFsm("IDLE")
    fake_bus = _FakeDecisionBus()
    fake_speaker = _FakeSpeaker()
    fake_sink = _FakeEventSink()
    fake_client = _FakeLlm()

    prompt_builder = PromptBuilder("Classifier prompt")
    labels = [
        LabelSpec(label="start", intent_class=IntentClass.ENERGIZE, action=Action.START),
        LabelSpec(label="stop", intent_class=IntentClass.DEENERGIZE, action=Action.STOP),
        LabelSpec(label="none", intent_class=IntentClass.META, action=None),
    ]
    scorer = LabelScorer(labels)
    validator = OutputValidator(cfg.thresholds, scorer.label_map, cfg.speed, cfg.max_total_ms)
    supervisor = SlmSupervisor(
        cfg.breaker, fake_client, prompt_builder, scorer, fake_sink, fake_clock, enabled=True
    )
    tee = SlmTee(cfg.tee, fake_fsm, fake_bus, fake_speaker, candidates=None, clock=fake_clock)

    admission = SlmAdmission(
        cfg=cfg,
        fsm=fake_fsm,
        supervisor=supervisor,
        prompt_builder=prompt_builder,
        client=fake_client,
        scorer=scorer,
        validator=validator,
        tee=tee,
        speaker=fake_speaker,
        sink=fake_sink,
        clock=fake_clock,
    )
    return admission, fake_sink, fake_clock, fake_client, fake_fsm


@pytest.mark.asyncio
async def test_admission_wake_not_confirmed(admission_setup) -> None:
    admission, sink, clock, _, _ = admission_setup

    ev = UtteranceUnmatched(
        event_id="ev1",
        text="start the belt",
        ingested_mono_ns=clock.now_mono_ns(),
        wake_confirmed=False,
    )
    await admission.on_unmatched(ev)

    assert len(sink.events) == 1
    res = sink.events[0]
    assert isinstance(res, SlmResult)
    assert res.outcome == Outcome.NO_COMMAND
    assert res.reason == "NOT_WAKE_CONFIRMED"


@pytest.mark.asyncio
async def test_admission_stale_input(admission_setup) -> None:
    admission, sink, clock, _, _ = admission_setup

    old_time_ns = clock.now_mono_ns() - 5_000_000_000
    ev = UtteranceUnmatched(
        event_id="ev_stale",
        text="start the belt",
        ingested_mono_ns=old_time_ns,
        wake_confirmed=True,
    )
    await admission.on_unmatched(ev)

    assert len(sink.events) == 1
    res = sink.events[0]
    assert isinstance(res, SlmResult)
    assert res.outcome == Outcome.TIMEOUT
    assert res.reason == "STALE_INPUT"


@pytest.mark.asyncio
async def test_admission_dedupe(admission_setup) -> None:
    admission, sink, clock, _, _ = admission_setup

    ev = UtteranceUnmatched(
        event_id="ev_dup",
        text="start the belt",
        ingested_mono_ns=clock.now_mono_ns(),
        wake_confirmed=True,
    )
    await admission.on_unmatched(ev)
    await asyncio.sleep(0.05)
    first_count = len(sink.events)

    await admission.on_unmatched(ev)
    assert len(sink.events) == first_count


@pytest.mark.asyncio
async def test_admission_matched_command_cancels(admission_setup) -> None:
    admission, sink, clock, fake_client, _ = admission_setup

    fake_client.delay_s = 0.5

    ev = UtteranceUnmatched(
        event_id="ev_cancel",
        text="start the belt",
        ingested_mono_ns=clock.now_mono_ns(),
        wake_confirmed=True,
    )
    await admission.on_unmatched(ev)

    await asyncio.sleep(0.05)
    admission.on_matched_command()

    await asyncio.sleep(0.1)
    cancelled_results = [
        e for e in sink.events if isinstance(e, SlmResult) and e.outcome == Outcome.CANCELLED
    ]
    assert len(cancelled_results) == 1
    assert cancelled_results[0].reason == "MATCHED_COMMAND"


@pytest.mark.asyncio
async def test_p5_privacy_sentinel_string_never_leaks(admission_setup) -> None:
    """P-5: Sentinel string in utterance never appears in SlmResult or ActionRequest meta."""
    admission, sink, clock, _, fake_fsm = admission_setup
    sentinel = "SECRET_OPERATOR_CONVERSATION_42"

    ev = UtteranceUnmatched(
        event_id="ev_priv",
        text=f"please start the conveyor {sentinel}",
        ingested_mono_ns=clock.now_mono_ns(),
        wake_confirmed=True,
    )
    await admission.on_unmatched(ev)
    await asyncio.sleep(0.05)

    for ev_out in sink.events:
        assert sentinel not in ev_out.model_dump_json()

    for sub in fake_fsm.submitted:
        for k, v in sub.meta.items():
            assert sentinel not in k
            assert sentinel not in v
