"""voting.py — Tri-state frame voting & verdict aggregation (§5.2 / T16)."""

from __future__ import annotations

from dataclasses import dataclass

from cv_node.contracts import FrameOutcome


@dataclass(frozen=True, slots=True)
class VoteResult:
    verdict: str  # "PASS" | "FAIL" | "FAIL_REVIEW" | "BOARD_NOT_ALIGNED"
    reason: str | None
    counts: dict[str, int]
    valid_frames: int
    on_ratio: float
    off_ratio: float
    confidence: float


def aggregate_votes(
    outcomes: list[FrameOutcome],
    *,
    min_valid: int = 10,
    pass_ratio: float = 0.80,
    fail_ratio: float = 0.80,
) -> VoteResult:
    """Aggregate per-frame tri-state outcomes into an inspection verdict.

    Normative rules (§5.2):
    - Mutually exclusive buckets: ``on``, ``off``, ``unsure``, ``no_module``.
    - ``valid = on + off + unsure``.
    - If ``valid < min_valid`` -> ``BOARD_NOT_ALIGNED`` (``reason="too_few_valid_frames"``).
    - ``on_ratio = on / valid``, ``off_ratio = off / valid``.
    - ``PASS`` if ``on_ratio >= pass_ratio``.
    - ``FAIL`` if ``off_ratio >= fail_ratio``.
    - Otherwise ``FAIL_REVIEW``.
    - ``confidence = max(on, off) / valid`` is descriptive only and NEVER overrides.
    """
    if not (0.5 < pass_ratio <= 1.0):
        raise ValueError(f"pass_ratio must be in (0.5, 1.0], got {pass_ratio}")
    if not (0.5 < fail_ratio <= 1.0):
        raise ValueError(f"fail_ratio must be in (0.5, 1.0], got {fail_ratio}")

    counts = {
        FrameOutcome.ON.value: 0,
        FrameOutcome.OFF.value: 0,
        FrameOutcome.UNSURE.value: 0,
        FrameOutcome.NO_MODULE.value: 0,
    }
    for outcome in outcomes:
        counts[outcome.value] += 1

    on = counts[FrameOutcome.ON.value]
    off = counts[FrameOutcome.OFF.value]
    unsure = counts[FrameOutcome.UNSURE.value]
    valid = on + off + unsure

    if valid < min_valid:
        return VoteResult(
            verdict="BOARD_NOT_ALIGNED",
            reason="too_few_valid_frames",
            counts=counts,
            valid_frames=valid,
            on_ratio=(on / valid if valid > 0 else 0.0),
            off_ratio=(off / valid if valid > 0 else 0.0),
            confidence=(max(on, off) / valid if valid > 0 else 0.0),
        )

    on_ratio = on / valid
    off_ratio = off / valid
    confidence = max(on, off) / valid

    if on_ratio >= pass_ratio:
        verdict = "PASS"
        reason = None
    elif off_ratio >= fail_ratio:
        verdict = "FAIL"
        reason = None
    else:
        verdict = "FAIL_REVIEW"
        reason = "ambiguous_votes"

    return VoteResult(
        verdict=verdict,
        reason=reason,
        counts=counts,
        valid_frames=valid,
        on_ratio=round(on_ratio, 6),
        off_ratio=round(off_ratio, 6),
        confidence=round(confidence, 6),
    )
