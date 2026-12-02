"""Unit tests for SlmTee ActionRequest gateway and SlmService startup lifecycle (U-7, U-10, P-3)."""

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
from slm_pipeline.config import SlmConfig, TeeConfig
from slm_pipeline.contracts import (
    ActionRequest,
    DecisionEvent,
    FsmSnapshot,
    IntentClass,
    IntentScore,
    Outcome,
    SlmRequest,
    TokenProb,
)
from slm_pipeline.service import SlmService
from slm_pipeline.tee import SlmTee
from slm_pipeline.validator import ValidationResult


class _FakeClock:
    def __init__(self, initial_mono_ns: int = 1_000_000_000) -> None:
        self._mono_ns = initial_mono_ns

    def now_mono_ns(self) -> int:
        return self._mono_ns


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
        self.token_map: dict[str, list[int]] = {
            "start": [101],
            "resume": [102],
            "pause": [103],
            "stop": [104],
            "speed": [105],
            "recover": [106],
            "status": [107],
            "why": [108],
            "help": [109],
            "none": [110],
        }

    async def score_first_token(
        self, prompt: str, *, n_probs: int, timeout_s: float
    ) -> list[TokenProb]:
        return list(self.scored_tokens)

    async def generate(
        self, prompt: str, *, max_tokens: int, temperature: float, stop: list[str], timeout_s: float
    ) -> str:
        return "Operating normally."

    async def tokenize(self, text: str) -> list[int]:
        return self.token_map.get(text.strip().lower(), [999])

    async def health(self) -> bool:
        return True

    async def props(self) -> dict[str, Any]:
        return {"model": "qwen3-0.5b-gguf"}


# ---------------------------------------------------------------------------
# SlmTee ActionRequest & DecisionBus gateway tests (U-7, P-3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tee_energize_submits_requires_confirmation_and_reads_back() -> None:
    cfg = TeeConfig(request_ttl_ms=3000, follow_ms=2000)
    fake_fsm = _FakeFsm("IDLE")
    fake_bus = _FakeDecisionBus()
    fake_speaker = _FakeSpeaker()
    fake_clock = _FakeClock(1_000_000_000)

    tee = SlmTee(cfg, fake_fsm, fake_bus, fake_speaker, candidates=None, clock=fake_clock)

    vr = ValidationResult(
        outcome=Outcome.ACTION,
        reason="OK",
        label="start",
        intent_class=IntentClass.ENERGIZE,
        action=Action.START,
    )
    req = SlmRequest(
        request_id="req123",
        event_id="ev123",
        text="start the belt",
        ingested_mono_ns=900_000_000,
        admitted_mono_ns=950_000_000,
        state_at_prompt="IDLE",
    )
    score = IntentScore(
        label_probs={"start": 0.95},
        mass=0.95,
        top=[("start", 0.95)],
        p1=0.95,
        p2=0.0,
        margin=0.95,
    )
    snap = fake_fsm.snapshot()

    action_id = await tee.run(vr, req, score, snap, prompt_version="p1")

    assert len(fake_fsm.submitted) == 1
    submitted = fake_fsm.submitted[0]
    assert submitted.request_id == action_id
    assert submitted.origin == "SLM"
    assert submitted.action == Action.START
    assert submitted.requires_confirmation is True
    assert "text" not in submitted.meta

    fake_bus.queue_event(DecisionEvent(request_id=action_id, verdict="NEED_CONFIRMATION"))
    await asyncio.sleep(0.05)

    assert any(call[0] == "READBACK_START" for call in fake_speaker.calls)


@pytest.mark.asyncio
async def test_tee_deenergize_has_no_confirmation() -> None:
    cfg = TeeConfig()
    fake_fsm = _FakeFsm("RUNNING")
    fake_bus = _FakeDecisionBus()
    fake_speaker = _FakeSpeaker()
    fake_clock = _FakeClock()

    tee = SlmTee(cfg, fake_fsm, fake_bus, fake_speaker, candidates=None, clock=fake_clock)

    vr = ValidationResult(
        outcome=Outcome.ACTION,
        reason="OK",
        label="stop",
        intent_class=IntentClass.DEENERGIZE,
        action=Action.STOP,
    )
    req = SlmRequest(
        request_id="req456",
        event_id="ev456",
        text="stop immediately",
        ingested_mono_ns=1000,
        admitted_mono_ns=2000,
        state_at_prompt="RUNNING",
    )
    score = IntentScore(
        label_probs={"stop": 0.98},
        mass=0.98,
        top=[("stop", 0.98)],
        p1=0.98,
        p2=0.0,
        margin=0.98,
    )

    await tee.run(vr, req, score, fake_fsm.snapshot(), prompt_version="p1")
    assert len(fake_fsm.submitted) == 1
    assert fake_fsm.submitted[0].requires_confirmation is False


@pytest.mark.asyncio
async def test_p3_confirmation_flag_on_energizing_param_recovery() -> None:
    """P-3: Every ACTION for ENERGIZE, PARAM, or RECOVERY has requires_confirmation=True."""
    fake_fsm = _FakeFsm("IDLE")
    fake_bus = _FakeDecisionBus()
    fake_speaker = _FakeSpeaker()
    fake_clock = _FakeClock()
    tee = SlmTee(TeeConfig(), fake_fsm, fake_bus, fake_speaker, candidates=None, clock=fake_clock)

    for cls in (IntentClass.ENERGIZE, IntentClass.PARAM, IntentClass.RECOVERY):
        act = (
            Action.START
            if cls == IntentClass.ENERGIZE
            else (Action.SET_SPEED if cls == IntentClass.PARAM else Action.RECOVER)
        )
        score = IntentScore(
            label_probs={"x": 0.9}, mass=0.9, top=[("x", 0.9)], p1=0.9, p2=0.0, margin=0.9
        )
        snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({act}))
        vr = ValidationResult(outcome=Outcome.ACTION, reason="OK", label="cmd", intent_class=cls, action=act)
        req = SlmRequest(
            request_id="r1",
            event_id="e1",
            text="cmd",
            ingested_mono_ns=100,
            admitted_mono_ns=200,
            state_at_prompt="IDLE",
        )

        await tee.run(vr, req, score, snap, "p1")
        assert fake_fsm.submitted[-1].requires_confirmation is True, f"Failed for {cls}"


# ---------------------------------------------------------------------------
# SlmService lifecycle tests (U-10)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_disabled_by_default() -> None:
    cfg = SlmConfig.default()
    assert cfg.enabled is False

    service = SlmService(cfg=cfg)
    ok = await service.initialize()
    assert ok is True
    assert service.admission is None


@pytest.mark.asyncio
async def test_service_startup_wiring_success() -> None:
    cfg = SlmConfig.default()
    cfg.enabled = True

    service = SlmService(
        cfg=cfg,
        fsm=_FakeFsm("IDLE"),
        bus=_FakeDecisionBus(),
        speaker=_FakeSpeaker(),
        sink=_FakeEventSink(),
        clock=_FakeClock(),
        client=_FakeLlm(),
    )

    ok = await service.initialize()
    assert ok is True
    assert service.admission is not None
    assert service.supervisor is not None
    assert service.supervisor.status.state in ("UP", "DOWN")

    await service.stop()
