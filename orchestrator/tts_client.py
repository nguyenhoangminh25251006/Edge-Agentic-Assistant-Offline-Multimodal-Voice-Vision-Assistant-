"""tts_client.py — Non-blocking ZeroMQ PUSH client from orchestrator to container-tts.

Emits JSON payloads matching ``tts/schemas.py`` (``TTSRequest``) over a ZeroMQ
PUSH socket (``zmq.NOBLOCK``) so an offline or slow TTS process never blocks the
orchestrator event loop or real-time control path.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from enum import IntEnum
from pathlib import Path
from typing import Callable

import zmq
from pydantic import BaseModel, Field

from constants.zmq_topics import TTSEndpoints
from schemas.arbiter import ArbiterDecision
from schemas.bridge import TelemetryFrame
from schemas.fsm import FsmStateChanged, SystemState

LOGGER = logging.getLogger("eaa.tts_client")


class TTSPriority(IntEnum):
    """Playback urgency tiers mirroring ``tts/schemas.py:PriorityEnum``."""

    CRITICAL = 0
    HIGH = 1
    NORMAL = 2
    LOW = 3


class TTSRequestPayload(BaseModel):
    """Wire-compatible mirror of ``tts/schemas.py:TTSRequest``."""

    request_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    text: str = Field(..., min_length=1)
    priority: TTSPriority = Field(default=TTSPriority.NORMAL)
    preempt: bool = Field(default=False)
    use_cache_only: bool = Field(default=False)
    timestamp: float = Field(default_factory=time.time)


class TTSPublisher:
    """Non-blocking ZeroMQ PUSH publisher for spoken feedback."""

    def __init__(
        self,
        endpoint: str | None = None,
        *,
        ipc_dir: str | Path | None = None,
        enabled: bool = True,
        on_request: Callable[[TTSRequestPayload], None] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.endpoint = endpoint or TTSEndpoints.default(ipc_dir).tts_pull
        self._enabled = enabled
        self._started = False
        self._on_request = on_request
        self._logger = logger or LOGGER
        self._context: zmq.Context | None = None
        self._socket: zmq.Socket | None = None
        self._sent = 0
        self._dropped = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def sent_count(self) -> int:
        return self._sent

    @property
    def dropped_count(self) -> int:
        return self._dropped

    def set_enabled(self, enabled: bool) -> None:
        """Enable or mute ZeroMQ TTS transmission at runtime."""
        self._enabled = bool(enabled)
        if self._enabled and self._started and self._socket is None:
            self.start()

    def set_on_request(self, callback: Callable[[TTSRequestPayload], None] | None) -> None:
        """Attach or chain an observer invoked for every spoken TTSRequest."""
        if callback is None:
            self._on_request = None
            return
        prev = self._on_request
        if prev is None:
            self._on_request = callback
            return

        def _chained(req: TTSRequestPayload) -> None:
            prev(req)
            callback(req)

        self._on_request = _chained

    def start(self) -> None:
        """Open and connect the ZeroMQ PUSH socket (if enabled)."""
        self._started = True
        if not self._enabled or self._socket is not None:
            return
        if self.endpoint.startswith("ipc://"):
            ipc_path = self.endpoint[len("ipc://") :]
            os.makedirs(os.path.dirname(ipc_path), exist_ok=True)
        self._context = zmq.Context()
        sock = self._context.socket(zmq.PUSH)
        sock.setsockopt(zmq.SNDHWM, 50)
        sock.setsockopt(zmq.LINGER, 0)
        sock.connect(self.endpoint)
        self._socket = sock
        self._logger.info("TTSPublisher connected to %s", self.endpoint)

    def speak(
        self,
        text: str,
        *,
        priority: TTSPriority = TTSPriority.NORMAL,
        preempt: bool = False,
        use_cache_only: bool = False,
        request_id: str | None = None,
    ) -> TTSRequestPayload:
        """Send a TTSRequest non-blockingly; never raises if TTS is offline."""
        req = TTSRequestPayload(
            request_id=request_id or uuid.uuid4().hex,
            text=text,
            priority=priority,
            preempt=preempt,
            use_cache_only=use_cache_only,
        )
        if self._on_request is not None:
            try:
                self._on_request(req)
            except Exception:
                self._logger.debug("TTS on_request callback failed", exc_info=True)

        if not self._enabled or self._socket is None:
            if not self._enabled:
                self._sent += 1
            else:
                self._dropped += 1
            return req

        try:
            self._socket.send_json(req.model_dump(), flags=zmq.NOBLOCK)
            self._sent += 1
        except zmq.Again:
            self._dropped += 1
            self._logger.debug("TTS queue full or consumer offline; dropped %r", text)
        except zmq.ZMQError as exc:
            self._dropped += 1
            self._logger.warning("TTS send failed (%s); dropped %r", exc, text)
        return req

    def close(self) -> None:
        """Close the ZeroMQ PUSH socket and terminate context."""
        if self._socket is not None:
            try:
                self._socket.close(linger=0)
            except Exception:
                pass
            self._socket = None
        if self._context is not None:
            try:
                self._context.term()
            except Exception:
                pass
            self._context = None


def format_transition_speech(
    change: FsmStateChanged,
) -> tuple[str, TTSPriority, bool] | None:
    """Map an FSM state transition to ``(text, priority, preempt)``."""
    prev, curr = change.previous, change.current
    if curr == SystemState.SAFETY_FAULT:
        return ("Emergency stop active. Conveyor halted.", TTSPriority.CRITICAL, True)
    if curr == SystemState.JAMMED:
        return ("Conveyor jam detected. Belt stopped.", TTSPriority.HIGH, True)
    if prev == SystemState.IDLE and curr == SystemState.RUNNING:
        return ("Conveyor started.", TTSPriority.NORMAL, False)
    if prev == SystemState.PAUSED and curr == SystemState.RUNNING:
        return ("Conveyor resumed.", TTSPriority.NORMAL, False)
    if curr == SystemState.PAUSED:
        return ("Conveyor paused.", TTSPriority.NORMAL, False)
    if curr == SystemState.RECOVERING:
        return ("Verifying clearance.", TTSPriority.NORMAL, False)
    if curr == SystemState.IDLE:
        if prev in (SystemState.RECOVERING, SystemState.SAFETY_FAULT):
            return ("Fault cleared. Conveyor ready.", TTSPriority.NORMAL, False)
        if prev in (SystemState.RUNNING, SystemState.PAUSED):
            return ("Conveyor stopped.", TTSPriority.NORMAL, False)
    return None


def format_arbiter_denial_speech(decision: ArbiterDecision) -> tuple[str, TTSPriority, bool]:
    """Build an operator-friendly refusal prompt when SafetyInvariantArbiter blocks an action."""
    reason = decision.reason_name.lower().replace("_", " ")
    return (
        f"Command rejected: {reason}.",
        TTSPriority.HIGH,
        False,
    )


def format_status_speech(
    state: SystemState,
    telemetry: TelemetryFrame | None,
) -> tuple[str, TTSPriority, bool]:
    """Build a spoken status summary for ``QUERY_STATUS``."""
    if telemetry is None:
        return (f"System state is {state.value}.", TTSPriority.LOW, False)
    current_a = telemetry.current_ma / 1000.0
    temp_c = telemetry.temp_c10 / 10.0
    return (
        (
            f"System state is {state.value}. "
            f"Belt speed {telemetry.speed_mms} millimeters per second, "
            f"current {current_a:.2f} amps, temperature {temp_c:.1f} degrees."
        ),
        TTSPriority.LOW,
        False,
    )


__all__ = [
    "TTSPriority",
    "TTSPublisher",
    "TTSRequestPayload",
    "format_arbiter_denial_speech",
    "format_status_speech",
    "format_transition_speech",
]
