"""Unit and property-based tests for OutputValidator rules V1-V10 (U-6, P-1, P-2)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

_ORCH_DIR = str(Path(__file__).resolve().parents[3])
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from schemas.fsm import Action
from slm_pipeline.config import SlotConfig, ThresholdConfig
from slm_pipeline.contracts import FsmSnapshot, IntentClass, IntentScore, Outcome, TokenProb
from slm_pipeline.scorer import LabelScorer, LabelSpec
from slm_pipeline.validator import OutputValidator


@pytest.fixture
def validator_setup() -> OutputValidator:
    cfg = ThresholdConfig()
    labels = {
        "start": LabelSpec(label="start", intent_class=IntentClass.ENERGIZE, action=Action.START),
        "stop": LabelSpec(label="stop", intent_class=IntentClass.DEENERGIZE, action=Action.STOP),
        "pause": LabelSpec(label="pause", intent_class=IntentClass.DEENERGIZE, action=Action.PAUSE),
        "speed": LabelSpec(
            label="speed", intent_class=IntentClass.PARAM, action=Action.SET_SPEED, needs_slot="speed"
        ),
        "status": LabelSpec(label="status", intent_class=IntentClass.INFO, action=None),
        "why": LabelSpec(label="why", intent_class=IntentClass.INFO, action=None),
        "help": LabelSpec(label="help", intent_class=IntentClass.INFO, action=None),
        "none": LabelSpec(label="none", intent_class=IntentClass.META, action=None),
    }
    speed_cfg = SlotConfig(min_mms=50, max_mms=500, require_unit=True)
    return OutputValidator(cfg, labels, speed_cfg, max_total_ms=6000.0)


def _make_score(top_label: str, p1: float, p2: float = 0.05, mass: float = 0.90) -> IntentScore:
    return IntentScore(
        label_probs={top_label: p1},
        mass=mass,
        top=[(top_label, p1), ("other", p2)],
        p1=p1,
        p2=p2,
        margin=p1 - p2,
    )


# ---------------------------------------------------------------------------
# Rules V1-V10 (U-6)
# ---------------------------------------------------------------------------


def test_v1_stale_result(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({Action.START}))
    score = _make_score("start", 0.90)
    res = validator_setup.validate(score, "start belt", snap, total_age_ms=6500.0)
    assert res.outcome == Outcome.TIMEOUT
    assert res.reason == "STALE_RESULT"


def test_v2_low_label_mass(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({Action.START}))
    score = _make_score("start", 0.30, mass=0.40)
    res = validator_setup.validate(score, "start belt", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.CLARIFY
    assert res.reason == "LOW_LABEL_MASS"
    assert res.speak_key == "CLARIFY_NONE"


def test_v3_none_silent(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({Action.START}))
    score = _make_score("none", 0.80, p2=0.10)
    res = validator_setup.validate(score, "nice weather", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.NO_COMMAND
    assert res.reason == "NONE_LABEL"


def test_v4_none_ambiguous(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({Action.START}))
    score = _make_score("none", 0.55, p2=0.35)
    res = validator_setup.validate(score, "maybe start", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.CLARIFY
    assert res.reason == "NONE_AMBIGUOUS"
    assert res.speak_key == "CLARIFY_TWO"


def test_v5_low_margin_or_p(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({Action.START}))
    score = _make_score("start", 0.70, p2=0.25)
    res = validator_setup.validate(score, "start", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.CLARIFY
    assert res.reason in ("LOW_P", "LOW_MARGIN")


def test_v6_info_answers(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(
        state="RUNNING", fsm_version=1, permitted=frozenset(), last_reason="ERR_ESTOP_ACTIVE"
    )

    score_status = _make_score("status", 0.90)
    res = validator_setup.validate(score_status, "what is status", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.ANSWER
    assert res.speak_key == "STATUS_RUNNING"

    score_why = _make_score("why", 0.90)
    res = validator_setup.validate(score_why, "why stopped", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.ANSWER
    assert res.speak_key == "REASON_ERR_ESTOP_ACTIVE"


def test_v7_v8_speed_slot(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="RUNNING", fsm_version=1, permitted=frozenset({Action.SET_SPEED}))

    score = _make_score("speed", 0.90)
    res = validator_setup.validate(score, "set speed 200", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.CLARIFY
    assert res.speak_key == "NEED_UNIT"

    res_range = validator_setup.validate(score, "set speed 600 mm/s", snap, total_age_ms=100.0)
    assert res_range.outcome == Outcome.REJECTED_RANGE
    assert res_range.speak_key == "SPEED_RANGE"


def test_v9_illegal_state(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(
        state="RUNNING", fsm_version=1, permitted=frozenset({Action.STOP, Action.PAUSE})
    )
    score = _make_score("start", 0.95, p2=0.01)
    res = validator_setup.validate(score, "start the belt", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.ILLEGAL_STATE
    assert res.reason == "NOT_PERMITTED"
    assert res.speak_key == "ILLEGAL_ACTION"


def test_v10_nominal_action(validator_setup: OutputValidator) -> None:
    snap = FsmSnapshot(state="IDLE", fsm_version=1, permitted=frozenset({Action.START}))
    score = _make_score("start", 0.95, p2=0.02)
    res = validator_setup.validate(score, "please start", snap, total_age_ms=100.0)
    assert res.outcome == Outcome.ACTION
    assert res.action == Action.START


# ---------------------------------------------------------------------------
# Property-based invariants (P-1, P-2)
# ---------------------------------------------------------------------------

_PROP_LABELS = [
    LabelSpec(label="start", intent_class=IntentClass.ENERGIZE, action=Action.START),
    LabelSpec(label="resume", intent_class=IntentClass.ENERGIZE, action=Action.RESUME),
    LabelSpec(label="pause", intent_class=IntentClass.DEENERGIZE, action=Action.PAUSE),
    LabelSpec(label="stop", intent_class=IntentClass.DEENERGIZE, action=Action.STOP),
    LabelSpec(
        label="speed", intent_class=IntentClass.PARAM, action=Action.SET_SPEED, needs_slot="speed"
    ),
    LabelSpec(label="recover", intent_class=IntentClass.RECOVERY, action=Action.RECOVER),
    LabelSpec(label="status", intent_class=IntentClass.INFO, action=None),
    LabelSpec(label="why", intent_class=IntentClass.INFO, action=None),
    LabelSpec(label="help", intent_class=IntentClass.INFO, action=None),
    LabelSpec(label="none", intent_class=IntentClass.META, action=None),
]
_PROP_SCORER = LabelScorer(_PROP_LABELS)
_PROP_VALIDATOR = OutputValidator(
    ThresholdConfig(),
    {spec.label: spec for spec in _PROP_LABELS},
    SlotConfig(min_mms=50, max_mms=500, require_unit=True),
)


@st.composite
def _random_score(draw) -> IntentScore:
    raw_floats = [draw(st.floats(min_value=0.0, max_value=1.0)) for _ in _PROP_LABELS]
    total = sum(raw_floats)
    if total > 0.99:
        scale = 0.99 / total
        raw_floats = [f * scale for f in raw_floats]
    tokens = [TokenProb(token=spec.label, prob=p) for spec, p in zip(_PROP_LABELS, raw_floats)]
    return _PROP_SCORER.score(tokens)


@st.composite
def _random_snapshot(draw) -> FsmSnapshot:
    state = draw(
        st.sampled_from(["IDLE", "RUNNING", "PAUSED", "JAMMED", "SAFETY_FAULT", "RECOVERING"])
    )
    actions = draw(st.sets(st.sampled_from(list(Action)), max_size=4))
    return FsmSnapshot(state=state, fsm_version=1, permitted=frozenset(actions))


@settings(max_examples=100)
@given(score=_random_score(), snap=_random_snapshot())
def test_p1_action_never_for_info_or_meta(score: IntentScore, snap: FsmSnapshot) -> None:
    """P-1: ACTION is never returned for an INFO or META label."""
    vr = _PROP_VALIDATOR.validate(score, "speed 100 mm/s", snap, total_age_ms=100.0)
    if vr.outcome == Outcome.ACTION:
        assert vr.intent_class not in (IntentClass.INFO, IntentClass.META)


@settings(max_examples=100)
@given(score=_random_score(), snap=_random_snapshot())
def test_p2_action_never_outside_permitted(score: IntentScore, snap: FsmSnapshot) -> None:
    """P-2: ACTION is never returned for an action outside snap.permitted."""
    vr = _PROP_VALIDATOR.validate(score, "speed 100 mm/s", snap, total_age_ms=100.0)
    if vr.outcome == Outcome.ACTION:
        assert vr.action in snap.permitted
