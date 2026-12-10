"""Tests for adaptive stop lead & 12-60 mm/s speed envelope (§5.1 / T43)."""

from __future__ import annotations

from pathlib import Path

import pytest

from state_event_extract.stop_lead import AdaptiveStopLead, validate_belt_speed


def test_speed_envelope_validation() -> None:
    assert validate_belt_speed(12.0) == 12.0
    assert validate_belt_speed(13.0) == 13.0
    assert validate_belt_speed(60.0) == 60.0

    with pytest.raises(ValueError):
        validate_belt_speed(11.9)
    with pytest.raises(ValueError):
        validate_belt_speed(60.1)
    with pytest.raises(ValueError):
        validate_belt_speed(20.0, max_validated_mms=13.0)


def test_t43_bucket_update_clamp_and_persistence(tmp_path: Path) -> None:
    buckets_file = tmp_path / "buckets.json"
    lead = AdaptiveStopLead(
        lead_px_per_mms=2.0,
        lead_gain=0.5,
        lead_max_px=160.0,
        buckets_path=buckets_file,
    )
    # Initial lead at 13 mm/s = 26 px
    assert lead.get_lead_px(13.0) == pytest.approx(26.0)

    # Overshoot: centre_y_final = 200 vs 0.5*480 = 240 -> error = +40 -> lead = 26 + 0.5*40 = 46
    err, updated = lead.record_stop_outcome(
        belt_speed_mms=13.0,
        frame_height_px=480,
        centre_y_final_px=200.0,
    )
    assert err == pytest.approx(40.0)
    assert updated == pytest.approx(46.0)

    # Reload across restart
    lead_reloaded = AdaptiveStopLead(buckets_path=buckets_file)
    assert lead_reloaded.get_lead_px(13.0) == pytest.approx(46.0)

    # Upper clamp at 160 px
    for _ in range(10):
        _, updated = lead_reloaded.record_stop_outcome(
            belt_speed_mms=13.0,
            frame_height_px=480,
            centre_y_final_px=0.0,
        )
    assert updated == pytest.approx(160.0)
