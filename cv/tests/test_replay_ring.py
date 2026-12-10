"""Tests for bounded 64-event replay ring (§4.2 / T21)."""

from __future__ import annotations

from state_event_extract.replay_ring import ReplayRingBuffer


def test_t21_replay_ring_bounds_and_truncation() -> None:
    ring = ReplayRingBuffer(capacity=64)
    for seq in range(1, 76):
        ring.append({"seq": seq, "kind": "cv.inspection", "jpeg_bytes": b"secret"})

    # Oldest retained is 75 - 64 + 1 = 12, newest is 75
    res = ring.query(from_seq=70)
    assert res["oldest_seq"] == 12
    assert res["newest_seq"] == 75
    assert res["truncated"] is False
    assert [e["seq"] for e in res["events"]] == [70, 71, 72, 73, 74, 75]
    assert all(e["replayed"] is True for e in res["events"])
    assert all("jpeg_bytes" not in e for e in res["events"])

    # Truncated when from_seq < oldest_seq
    trunc = ring.query(from_seq=5)
    assert trunc["truncated"] is True
    assert trunc["oldest_seq"] == 12
    assert len(trunc["events"]) == 64

    # Empty when from_seq > newest_seq
    empty = ring.query(from_seq=76)
    assert empty["truncated"] is False
    assert empty["events"] == []
