"""contracts.py — Abstract Protocol interfaces for the EAA orchestrator.

Defines the async boundaries between control (FSMEngine, SafetyInvariantArbiter,
McuBridgeWorker) and event (EventRouter, TelemetryRingBuffer, PersistenceWorker)
modules so each can be developed, tested, and replaced independently.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from schemas.arbiter import SensorReading
from schemas.bridge import McuEventFrame, TelemetryFrame
from schemas.events import EventEnvelope
from schemas.fsm import Action, FsmStateChanged


@runtime_checkable
class SensorSource(Protocol):
    """Supplier of the most-recent sensor snapshot."""

    async def latest(self) -> SensorReading: ...


@runtime_checkable
class FsmObserver(Protocol):
    """Listener notified whenever the FSM engine completes a state transition."""

    async def on_state_changed(self, event: FsmStateChanged) -> None: ...


@runtime_checkable
class BridgeCommandSink(Protocol):
    """Receives Action decisions from the arbiter for transmission to the MCU."""

    async def send_action(
        self,
        action: Action,
        setpoint_mms: int | None,
        cmd_id: int,
        ttl_ms: int,
    ) -> None: ...


@runtime_checkable
class TelemetryListener(Protocol):
    """Consumer of decoded telemetry frames delivered by the bridge worker."""

    async def on_telemetry(self, frame: TelemetryFrame) -> None: ...


@runtime_checkable
class McuEventListener(Protocol):
    """Consumer of unsolicited MCU event frames delivered by the bridge worker."""

    async def on_mcu_event(self, event: McuEventFrame) -> None: ...


class SubmitOutcome(StrEnum):
    QUEUED = "queued"
    FILTERED = "filtered"
    DROPPED = "dropped"
    STOPPED = "stopped"


class EventSink(Protocol):
    """A consumer of normalized events (the ring buffer in production)."""

    async def push(self, event: EventEnvelope) -> None: ...


class PersistenceSink(Protocol):
    """A non-blocking persistence queue used by the ring buffer."""

    async def submit(self, event: EventEnvelope) -> SubmitOutcome: ...


__all__ = [
    "BridgeCommandSink",
    "EventSink",
    "FsmObserver",
    "McuEventListener",
    "PersistenceSink",
    "SensorSource",
    "SubmitOutcome",
    "TelemetryListener",
]
