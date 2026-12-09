"""stop_lead.py — Adaptive stop lead, speed envelope validation & bucket persistence (§5.1 / T43)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from cv_node.config import MAX_BELT_SPEED_MMS, MIN_BELT_SPEED_MMS

LOGGER = logging.getLogger(__name__)


def validate_belt_speed(speed_mms: float, *, max_validated_mms: float | None = None) -> float:
    """Validate belt speed against the MCU 12-60 mm/s envelope (and optional HIL cap)."""
    speed = float(speed_mms)
    if not (MIN_BELT_SPEED_MMS <= speed <= MAX_BELT_SPEED_MMS):
        raise ValueError(
            f"belt_speed_mms={speed} outside supported [{MIN_BELT_SPEED_MMS}, {MAX_BELT_SPEED_MMS}] mm/s"
        )
    if max_validated_mms is not None and speed > max_validated_mms:
        raise ValueError(
            f"belt_speed_mms={speed} exceeds validated deployment cap {max_validated_mms} mm/s"
        )
    return speed


class AdaptiveStopLead:
    """Manages per-speed lead buckets and adaptive stop-error updates.

    Normative rules (§5.1):
    - Initial estimate: ``lead_px = lead_px_per_mms * belt_speed_mms`` (default 2.0 px/mm/s).
    - Bucket key: ``str(round(belt_speed_mms))`` (nearest 1 mm/s).
    - Update after physical stop:
        ``stop_error_px = 0.5 * frame_height - centre_y_final``
        ``lead_px := clamp(lead_px + lead_gain * stop_error_px, 0, lead_max_px)``
    - Persists buckets to JSON across restarts.
    """

    def __init__(
        self,
        *,
        lead_px_per_mms: float = 2.0,
        lead_gain: float = 0.5,
        lead_max_px: float = 160.0,
        buckets_path: Path | None = None,
    ) -> None:
        self._lead_px_per_mms = float(lead_px_per_mms)
        self._lead_gain = float(lead_gain)
        self._lead_max_px = float(lead_max_px)
        self._buckets_path = buckets_path
        self._buckets: dict[str, float] = {}
        if buckets_path is not None:
            self._load()

    def _bucket_key(self, belt_speed_mms: float) -> str:
        return str(int(round(belt_speed_mms)))

    def get_lead_px(self, belt_speed_mms: float) -> float:
        key = self._bucket_key(belt_speed_mms)
        if key in self._buckets:
            return self._buckets[key]
        initial = self._lead_px_per_mms * float(belt_speed_mms)
        return max(0.0, min(self._lead_max_px, initial))

    def should_trigger(
        self,
        *,
        center_y_px: float,
        frame_height_px: int,
        belt_speed_mms: float,
    ) -> tuple[bool, float]:
        """Return ``(triggered, lead_px)`` when target reaches ``0.5 * H - lead_px``."""
        lead_px = self.get_lead_px(belt_speed_mms)
        trigger_line_y = 0.5 * float(frame_height_px) - lead_px
        return center_y_px >= trigger_line_y, lead_px

    def record_stop_outcome(
        self,
        *,
        belt_speed_mms: float,
        frame_height_px: int,
        centre_y_final_px: float,
    ) -> tuple[float, float]:
        """Update and persist the speed bucket after a completed stop.

        Returns ``(stop_error_px, updated_lead_px)``.
        """
        key = self._bucket_key(belt_speed_mms)
        current_lead = self.get_lead_px(belt_speed_mms)
        stop_error_px = 0.5 * float(frame_height_px) - float(centre_y_final_px)
        updated = max(
            0.0,
            min(self._lead_max_px, current_lead + self._lead_gain * stop_error_px),
        )
        self._buckets[key] = round(updated, 4)
        self._save()
        return round(stop_error_px, 4), self._buckets[key]

    @property
    def buckets(self) -> dict[str, float]:
        return dict(self._buckets)

    def _load(self) -> None:
        if self._buckets_path is None or not self._buckets_path.exists():
            return
        try:
            raw = json.loads(self._buckets_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._buckets = {
                    str(k): max(0.0, min(self._lead_max_px, float(v)))
                    for k, v in raw.items()
                }
        except (OSError, ValueError) as exc:
            LOGGER.warning("Failed to load lead buckets from %s: %s", self._buckets_path, exc)

    def _save(self) -> None:
        if self._buckets_path is None:
            return
        try:
            self._buckets_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._buckets_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._buckets, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self._buckets_path)
        except OSError as exc:
            LOGGER.warning("Failed to persist lead buckets to %s: %s", self._buckets_path, exc)
