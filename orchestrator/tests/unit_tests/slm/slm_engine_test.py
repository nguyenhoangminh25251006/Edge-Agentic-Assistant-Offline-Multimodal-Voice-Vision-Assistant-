"""Unit tests for LlamaServerClient, LabelScorer, and SlmSupervisor (U-4, U-5, U-8)."""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

_ORCH_DIR = str(Path(__file__).resolve().parents[3])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from schemas.fsm import Action
from slm_pipeline.client import LlamaServerClient
from slm_pipeline.config import BreakerConfig
from slm_pipeline.contracts import IntentClass, LlmError, TokenProb
from slm_pipeline.prompt import PromptBuilder
from slm_pipeline.scorer import LabelScorer, LabelSpec
from slm_pipeline.supervisor import SlmSupervisor


class _FakeClock:
    def __init__(self, initial_mono_ns: int = 1_000_000_000) -> None:
        self._mono_ns = initial_mono_ns

    def now_mono_ns(self) -> int:
        return self._mono_ns


class _FakeEventSink:
    def __init__(self) -> None:
        self.events: list[BaseModel] = []

    async def publish(self, payload: BaseModel) -> None:
        self.events.append(payload)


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
# LlamaServerClient response parsing & HTTP error handling (U-4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_shape_a_probs() -> None:
    """Shape A: completion_probabilities[0].probs[] with tok_str and prob."""
    mock_data = {
        "content": "start",
        "completion_probabilities": [
            {
                "probs": [
                    {"tok_str": "start", "prob": 0.85},
                    {"tok_str": "resume", "prob": 0.10},
                    {"tok_str": "stop", "prob": 0.05},
                ]
            }
        ],
    }

    async def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=mock_data)

    client = LlamaServerClient(transport=httpx.MockTransport(handle_request))
    try:
        tokens = await client.score_first_token("test prompt", n_probs=3, timeout_s=1.0)
        assert len(tokens) == 3
        assert tokens[0].token == "start"
        assert tokens[0].prob == 0.85
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_parse_shape_b_top_logprobs() -> None:
    """Shape B: completion_probabilities[0].top_logprobs[] with token and logprob."""
    mock_data = {
        "content": "stop",
        "completion_probabilities": [
            {
                "top_logprobs": [
                    {"token": "stop", "logprob": math.log(0.90)},
                    {"token": "pause", "logprob": math.log(0.08)},
                ]
            }
        ],
    }

    async def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=mock_data)

    client = LlamaServerClient(transport=httpx.MockTransport(handle_request))
    try:
        tokens = await client.score_first_token("test prompt", n_probs=2, timeout_s=1.0)
        assert len(tokens) == 2
        assert tokens[0].token == "stop"
        assert pytest.approx(tokens[0].prob, 0.01) == 0.90
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_error_http_503() -> None:
    async def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    client = LlamaServerClient(transport=httpx.MockTransport(handle_request))
    try:
        with pytest.raises(LlmError) as exc_info:
            await client.score_first_token("prompt", n_probs=1, timeout_s=1.0)
        assert exc_info.value.kind == "HTTP_5XX"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_error_bad_body() -> None:
    async def handle_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not valid json")

    client = LlamaServerClient(transport=httpx.MockTransport(handle_request))
    try:
        with pytest.raises(LlmError) as exc_info:
            await client.score_first_token("prompt", n_probs=1, timeout_s=1.0)
        assert exc_info.value.kind == "BAD_BODY"
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# LabelScorer scoring & token verification (U-5)
# ---------------------------------------------------------------------------


@pytest.fixture
def standard_labels() -> list[LabelSpec]:
    return [
        LabelSpec(label="start", intent_class=IntentClass.ENERGIZE, action=Action.START),
        LabelSpec(label="resume", intent_class=IntentClass.ENERGIZE, action=Action.RESUME),
        LabelSpec(label="pause", intent_class=IntentClass.DEENERGIZE, action=Action.PAUSE),
        LabelSpec(label="stop", intent_class=IntentClass.DEENERGIZE, action=Action.STOP),
        LabelSpec(
            label="speed", intent_class=IntentClass.PARAM, action=Action.SET_SPEED, needs_slot="speed"
        ),
        LabelSpec(label="none", intent_class=IntentClass.META, action=None),
    ]


def test_score_basic_and_margin(standard_labels: list[LabelSpec]) -> None:
    scorer = LabelScorer(standard_labels)
    tokens = [
        TokenProb(token="start", prob=0.70),
        TokenProb(token="resume", prob=0.15),
        TokenProb(token="random_word", prob=0.10),
    ]

    score = scorer.score(tokens)
    assert score.label_probs["start"] == 0.70
    assert score.label_probs["resume"] == 0.15
    assert "random_word" not in score.label_probs
    assert pytest.approx(score.mass, 0.001) == 0.85
    assert score.p1 == 0.70
    assert score.p2 == 0.15
    assert pytest.approx(score.margin, 0.001) == 0.55


def test_score_case_and_whitespace_merging(standard_labels: list[LabelSpec]) -> None:
    scorer = LabelScorer(standard_labels)
    tokens = [
        TokenProb(token=" start", prob=0.50),
        TokenProb(token="Start\n", prob=0.30),
    ]

    score = scorer.score(tokens)
    assert pytest.approx(score.label_probs["start"], 0.001) == 0.80
    assert score.p1 == 0.80
    assert score.margin == 0.80


def test_score_excess_prob_sum_rejected(standard_labels: list[LabelSpec]) -> None:
    scorer = LabelScorer(standard_labels)
    tokens = [
        TokenProb(token="start", prob=0.80),
        TokenProb(token="resume", prob=0.50),
    ]
    with pytest.raises(ValueError):
        scorer.score(tokens)


@pytest.mark.asyncio
async def test_verify_labels_success(standard_labels: list[LabelSpec]) -> None:
    scorer = LabelScorer(standard_labels)
    ok, failures = await scorer.verify_labels(_FakeLlm())
    assert ok is True
    assert len(failures) == 0


@pytest.mark.asyncio
async def test_verify_labels_multi_token_failure(standard_labels: list[LabelSpec]) -> None:
    scorer = LabelScorer(standard_labels)
    fake_llm = _FakeLlm()
    fake_llm.token_map["start"] = [101, 102]

    ok, failures = await scorer.verify_labels(fake_llm)
    assert ok is False
    assert any("start" in f for f in failures)


# ---------------------------------------------------------------------------
# SlmSupervisor circuit breaker & canary probes (U-8)
# ---------------------------------------------------------------------------


@pytest.fixture
def supervisor_setup() -> tuple[SlmSupervisor, _FakeEventSink, _FakeLlm]:
    cfg = BreakerConfig(
        failure_threshold=3,
        open_s_initial=1.0,
        open_s_max=4.0,
        canary_interval_s=5.0,
        canary_timeout_ms=1000.0,
        degraded_latency_ms=3000.0,
    )
    fake_client = _FakeLlm()
    prompt_builder = PromptBuilder("Classifier system prompt")
    scorer = LabelScorer([LabelSpec(label="start", intent_class=IntentClass.ENERGIZE, action=None)])
    fake_sink = _FakeEventSink()
    fake_clock = _FakeClock()

    sup = SlmSupervisor(
        cfg=cfg,
        client=fake_client,
        prompt_builder=prompt_builder,
        scorer=scorer,
        sink=fake_sink,
        clock=fake_clock,
        enabled=True,
    )
    return sup, fake_sink, fake_client


def test_three_failures_open_breaker(supervisor_setup) -> None:
    sup, _, _ = supervisor_setup
    assert sup.breaker == "CLOSED"
    assert sup.status.state == "UP"

    sup.report_failure("TIMEOUT")
    assert sup.breaker == "CLOSED"

    sup.report_failure("TIMEOUT")
    assert sup.breaker == "CLOSED"

    sup.report_failure("TIMEOUT")
    assert sup.breaker == "OPEN"
    assert sup.status.state == "DOWN"


@pytest.mark.asyncio
async def test_canary_probe_success_and_failure(supervisor_setup) -> None:
    sup, _, fake_client = supervisor_setup

    fake_client.scored_tokens = [TokenProb(token="start", prob=0.88)]
    assert await sup.run_canary() is True

    fake_client.scored_tokens = [TokenProb(token="stop", prob=0.90)]
    assert await sup.run_canary() is False


def test_degraded_state_on_high_latency(supervisor_setup) -> None:
    sup, _, _ = supervisor_setup

    for _ in range(10):
        sup.report_success(3500.0)

    assert sup.status.state == "DEGRADED"
