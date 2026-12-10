"""Tests for tri-state frame voting (§5.2 / T16)."""

from __future__ import annotations

import pytest

from schemas import FrameOutcome
from state_event_extract.voting import aggregate_votes


def _outcomes(on: int, off: int, unsure: int, no_module: int = 0) -> list[FrameOutcome]:
    return (
        [FrameOutcome.ON] * on
        + [FrameOutcome.OFF] * off
        + [FrameOutcome.UNSURE] * unsure
        + [FrameOutcome.NO_MODULE] * no_module
    )


@pytest.mark.parametrize(
    ("on", "off", "unsure", "expected"),
    [
        (15, 0, 0, "PASS"),
        (0, 15, 0, "FAIL"),
        (3, 12, 0, "FAIL"),
        (3, 0, 12, "FAIL_REVIEW"),
        (3, 6, 6, "FAIL_REVIEW"),
        (12, 3, 0, "PASS"),
        (11, 4, 0, "FAIL_REVIEW"),
    ],
)
def test_t16_normative_vectors(on: int, off: int, unsure: int, expected: str) -> None:
    res = aggregate_votes(_outcomes(on, off, unsure), min_valid=10, pass_ratio=0.80, fail_ratio=0.80)
    assert res.verdict == expected


def test_board_not_aligned_when_valid_below_min() -> None:
    res = aggregate_votes(_outcomes(9, 0, 0, no_module=6), min_valid=10)
    assert res.verdict == "BOARD_NOT_ALIGNED"
    assert res.reason == "too_few_valid_frames"
    assert res.valid_frames == 9


def test_ratio_bounds_enforced() -> None:
    with pytest.raises(ValueError):
        aggregate_votes([], pass_ratio=0.5)
    with pytest.raises(ValueError):
        aggregate_votes([], fail_ratio=1.1)
