"""replay_ring.py — Bounded 64-event in-memory replay buffer (§4.2 / T21)."""

from __future__ import annotations

from collections import deque
from typing import Any


class ReplayRingBuffer:
    """Retains the latest ``capacity`` sequenced events (no snapshot JPEGs)."""

    def __init__(self, capacity: int = 64) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._capacity = capacity
        self._events: deque[dict[str, Any]] = deque(maxlen=capacity)

    @property
    def capacity(self) -> int:
        return self._capacity

    def clear(self) -> None:
        self._events.clear()

    def append(self, event: dict[str, Any]) -> None:
        """Store a shallow copy of a sequenced event (``seq`` required)."""
        if "seq" not in event:
            raise ValueError("ReplayRingBuffer requires 'seq' in event")
        item = dict(event)
        item.pop("jpeg_bytes", None)
        self._events.append(item)

    def range_bounds(self) -> tuple[int | None, int | None]:
        if not self._events:
            return None, None
        return int(self._events[0]["seq"]), int(self._events[-1]["seq"])

    def query(self, from_seq: int) -> dict[str, Any]:
        """Return replay payload slice from ``from_seq`` in ascending ``seq`` order."""
        oldest, newest = self.range_bounds()
        if oldest is None or newest is None:
            return {
                "oldest_seq": None,
                "newest_seq": None,
                "truncated": False,
                "events": [],
            }

        truncated = from_seq < oldest
        if from_seq > newest:
            events: list[dict[str, Any]] = []
        else:
            events = []
            for ev in self._events:
                if int(ev["seq"]) >= from_seq:
                    replayed_ev = dict(ev)
                    replayed_ev["replayed"] = True
                    events.append(replayed_ev)

        return {
            "oldest_seq": oldest,
            "newest_seq": newest,
            "truncated": truncated,
            "events": events,
        }
