"""main.py — Unified entry point for the EAA orchestrator.

Consolidates:
1. Control Pipeline: FSMEngine + SafetyInvariantArbiter + McuBridgeWorker + FeedableSensorSource
2. Event Pipeline: EventRouter + TelemetryRingBuffer + SQLite WAL persistence
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, AsyncIterator

import yaml
import zmq
import zmq.asyncio

from bridge.transport import ByteTransport, MockMcuTransport, UnixSocketTransport
from bridge.worker import McuBridgeWorker
from config import OrchestratorSettings, Settings
from constants.zmq_topics import (
    TOPIC_CV_HEALTH,
    TOPIC_CV_INSPECTION,
    TOPIC_CV_STOP_REQUEST,
    TOPIC_HMI_CV_DETECTION,
    TOPIC_HMI_INSPECTION,
    TOPIC_SENSOR_SNAPSHOT,
    TOPIC_UI_COMMAND,
    CvEndpoints,
    HmiEndpoints,
    RouterEndpoints,
    TTSEndpoints,
)
from contracts import FsmObserver
from cv_coordinator import CvCoordinator
from db_client.cv_store import CvInspectionStore
from db_client.database import Database
from db_client.repository import (
    HalfSyncHalfAsyncPersistenceWorker,
    TelemetryRepository,
)
from event_router.event_router import EventRouter
from fsm.engine import FSMEngine
from hmi_publisher import HmiPublisher
from safety.arbiter import SafetyInvariantArbiter
from schemas.arbiter import ArbiterDecision, SensorReading
from schemas.bridge import BridgeHealth, McuEventFrame, McuEventKind, TelemetryFrame
from schemas.events import (
    CVFramePayload,
    EventEnvelope,
    EventSource,
    EventType,
    IntentPayload,
    SensorSnapshotPayload,
    UICommandPayload,
)
from schemas.fsm import (
    Action,
    FsmEvent,
    FsmSnapshot,
    FsmStateChanged,
    FsmTrigger,
    SystemState,
)
from schemas.telemetry import PersistenceStats, RingBufferStats, RouterStats
from slm_pipeline.config import SlmConfig
from slm_pipeline.contracts import ActionRequest, DecisionEvent, UtteranceUnmatched
from slm_pipeline.service import SlmService
from telemetry_ring.ring_buffer import TelemetryRingBuffer
from tts_client import (
    TTSPriority,
    TTSPublisher,
    TTSRequestPayload,
    format_arbiter_denial_speech,
    format_status_speech,
    format_transition_speech,
)

LOGGER = logging.getLogger("eaa.main")

# Canonical mapping from UI actions & STT intents (legacy + stt-pipeline CMD_*) to FsmTrigger
_ACTION_TO_TRIGGER: dict[str, FsmTrigger] = {
    "start": FsmTrigger.START_CMD,
    "start_cmd": FsmTrigger.START_CMD,
    "cmd_start": FsmTrigger.START_CMD,
    "stop": FsmTrigger.STOP_CMD,
    "stop_cmd": FsmTrigger.STOP_CMD,
    "cmd_stop": FsmTrigger.STOP_CMD,
    "pause": FsmTrigger.PAUSE_CMD,
    "pause_cmd": FsmTrigger.PAUSE_CMD,
    "cmd_pause": FsmTrigger.PAUSE_CMD,
    "resume": FsmTrigger.RESUME_CMD,
    "resume_cmd": FsmTrigger.RESUME_CMD,
    "cmd_resume": FsmTrigger.RESUME_CMD,
    "set_speed": FsmTrigger.SET_SPEED_CMD,
    "set_speed_cmd": FsmTrigger.SET_SPEED_CMD,
    "cmd_set_speed": FsmTrigger.SET_SPEED_CMD,
    "verify_clearance": FsmTrigger.VERIFY_CLEARANCE,
    "clear_jam": FsmTrigger.VERIFY_CLEARANCE,
    "cmd_clear_jam": FsmTrigger.VERIFY_CLEARANCE,
    "fault_cleared": FsmTrigger.FAULT_CLEARED,
    "clear_fault": FsmTrigger.FAULT_CLEARED,
    "reset_fault": FsmTrigger.FAULT_CLEARED,
    "cmd_reset_fault": FsmTrigger.FAULT_CLEARED,
    "safety_event": FsmTrigger.SAFETY_EVENT,
    "estop": FsmTrigger.SAFETY_EVENT,
    "cmd_estop": FsmTrigger.SAFETY_EVENT,
}


class InMemoryDecisionBus:
    """In-memory pub-sub bus for DecisionEvent streaming."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[asyncio.Queue[DecisionEvent]]] = {}

    async def publish(self, event: DecisionEvent) -> None:
        for q in list(self._subscribers.get(event.request_id, [])):
            await q.put(event)

    async def subscribe(self, request_id: str) -> AsyncIterator[DecisionEvent]:
        q: asyncio.Queue[DecisionEvent] = asyncio.Queue()
        self._subscribers.setdefault(request_id, []).append(q)
        try:
            while True:
                ev = await q.get()
                yield ev
                if ev.verdict in ("ACCEPT", "REJECT", "EXPIRED", "CONFIRMED", "CANCELLED"):
                    break
        finally:
            if request_id in self._subscribers and q in self._subscribers[request_id]:
                self._subscribers[request_id].remove(q)
                if not self._subscribers[request_id]:
                    del self._subscribers[request_id]


class PipelineSpeaker:
    """Speaker interface formatting keys from phrases.yaml and forwarding to TTSPublisher."""

    def __init__(
        self,
        logger: logging.Logger,
        tts: TTSPublisher | None = None,
        phrases_path: Path | None = None,
    ) -> None:
        self._logger = logger
        self._tts = tts
        self.spoken: list[tuple[str, dict[str, object]]] = []
        path = phrases_path or (
            Path(__file__).resolve().parent / "slm_pipeline" / "resources" / "phrases.yaml"
        )
        try:
            with open(path, "r", encoding="utf-8") as f:
                self._phrases: dict[str, str] = yaml.safe_load(f) or {}
        except OSError:
            self._phrases = {}

    async def say(self, key: str, **params: object) -> None:
        self.spoken.append((key, params))
        self._logger.info("SPEAKER | %s %s", key, params if params else "")
        if self._tts is not None:
            template = self._phrases.get(key)
            if template:
                try:
                    rendered = template.format(**params)
                except KeyError:
                    rendered = template
            else:
                rendered = key.lower().replace("_", " ")
            priority = (
                TTSPriority.HIGH
                if key.startswith(("READBACK_", "REASON_", "ILLEGAL_"))
                else TTSPriority.NORMAL
            )
            self._tts.speak(rendered, priority=priority)


class PipelineSlmSink:
    """EventSink publishing SLM results and status to logging and observers."""

    def __init__(
        self,
        logger: logging.Logger,
        on_publish: Callable[[Any], None] | None = None,
    ) -> None:
        self._logger = logger
        self._on_publish = on_publish
        self.published: list[Any] = []

    async def publish(self, payload: Any) -> None:
        self.published.append(payload)
        self._logger.info("SLM_SINK | %s", getattr(payload, "event_type", type(payload).__name__))
        if self._on_publish is not None:
            try:
                self._on_publish(payload)
            except Exception:
                self._logger.debug("SLM sink observer callback failed", exc_info=True)


class FeedableSensorSource:
    """In-memory SensorSource updated dynamically by bridge telemetry or tests."""

    def __init__(self, initial_reading: SensorReading | None = None) -> None:
        self._reading: SensorReading = initial_reading or SensorReading(
            estop_closed=True,
            pe_clear=True,
            hb_valid=True,
            fault_latched=False,
            motor_enabled=False,
            sensors_ok=True,
            motor_current_ma=0.0,
            conveyor_speed_mms=0.0,
            infrared_temp_celsius=25.0,
            sensor_timestamp_ms=None,
            link_state="up",
            last_frame_age_ms=10.0,
        )
        self._lock = asyncio.Lock()

    async def latest(self) -> SensorReading:
        async with self._lock:
            return self._reading

    async def feed(self, reading: SensorReading) -> None:
        async with self._lock:
            self._reading = reading


class OrchestratorPipeline(FsmObserver):
    """Integrated control pipeline managing FSM, Safety Arbiter, and Bridge Worker."""

    def __init__(
        self,
        settings: OrchestratorSettings | None = None,
        *,
        transport: ByteTransport | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._settings = settings or OrchestratorSettings()
        self._logger = logger or logging.getLogger(__name__)
        self._hmi: HmiPublisher | None = None
        self._sensor_source = FeedableSensorSource()

        self._arbiter = SafetyInvariantArbiter(
            self._sensor_source,
            max_current_ma=self._settings.max_current_ma,
            max_temp_celsius=self._settings.max_temp_celsius,
            min_speed_mms=self._settings.min_speed_mms,
            max_speed_mms=self._settings.max_speed_mms,
            min_stt_confidence=self._settings.min_stt_confidence,
            max_intent_age_ms=self._settings.max_intent_age_ms,
            logger=self._logger.getChild("arbiter"),
        )

        self._fsm = FSMEngine(
            initial_state=SystemState(self._settings.initial_state),
            observers=[self],
            anti_flap_lockout_s=self._settings.anti_flap_lockout_s,
            logger=self._logger.getChild("fsm"),
        )

        if transport is not None:
            self._transport = transport
        elif self._settings.transport_profile == "mock":
            mpu_tr, _ = MockMcuTransport.linked_pair()
            self._transport = mpu_tr
        else:
            self._transport = UnixSocketTransport(self._settings.socket_path)

        self._bridge = McuBridgeWorker(
            self._transport,
            telemetry_listener=self._on_bridge_telemetry,
            mcu_event_listener=self._on_bridge_mcu_event,
            link_lost_callback=self._on_bridge_link_lost,
            heartbeat_interval_s=self._settings.heartbeat_interval_s,
            hello_retry_interval_s=self._settings.hello_retry_interval_s,
            stale_threshold_ms=self._settings.stale_threshold_ms,
            lost_threshold_ms=self._settings.lost_threshold_ms,
            default_ttl_ms=self._settings.default_ttl_ms,
            logger=self._logger.getChild("bridge"),
        )

        self._decision_bus = InMemoryDecisionBus()
        self._last_arbiter_decision: ArbiterDecision | None = None
        self._pre_approved_decision: tuple[Action, ArbiterDecision] | None = None
        self._current_setpoint_mms: int | None = None
        self._running = False

    @property
    def current_setpoint_mms(self) -> int | None:
        return self._current_setpoint_mms

    @property
    def decision_bus(self) -> InMemoryDecisionBus:
        return self._decision_bus

    @property
    def arbiter(self) -> SafetyInvariantArbiter:
        return self._arbiter

    def snapshot(self) -> FsmSnapshot:
        """FS-SLM-1: Export snapshot directly through orchestrator pipeline."""
        return self._fsm.get_snapshot()

    def latest_telemetry_dict(self) -> dict[str, Any]:
        """Synchronous live sensor summary for SLM v2kd context."""
        r = self._sensor_source._reading
        return {
            "speed_mms": r.conveyor_speed_mms,
            "current_ma": r.motor_current_ma,
            "temp_c": r.infrared_temp_celsius,
            "estop_closed": r.estop_closed,
            "pe_clear": r.pe_clear,
            "fault_latched": r.fault_latched,
        }

    @property
    def fsm_state(self) -> SystemState:
        return self._fsm.state

    @property
    def fsm(self) -> FSMEngine:
        return self._fsm

    @property
    def bridge(self) -> McuBridgeWorker:
        return self._bridge

    @property
    def bridge_health(self) -> BridgeHealth:
        return self._bridge.health

    @property
    def arbiter_stats(self) -> dict[str, Any]:
        return self._arbiter.stats()

    async def start(self) -> None:
        """Start bridge worker."""
        if self._running:
            return
        self._running = True
        await self._bridge.start()
        self._logger.info("OrchestratorPipeline started (initial_state=%s)", self._fsm.state)

    async def stop(self) -> None:
        """Stop bridge worker cleanly."""
        self._running = False
        await self._bridge.stop()
        self._logger.info("OrchestratorPipeline stopped")

    async def submit_event(
        self,
        trigger: str | FsmTrigger,
        origin: str = "ui",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Inject an event into the control pipeline."""
        payload = payload or {}
        try:
            trig_enum = FsmTrigger(trigger) if isinstance(trigger, str) else trigger
        except ValueError:
            return {
                "accepted": False,
                "state": self._fsm.state.value,
                "arbiter_decision": None,
                "detail": f"Unknown trigger: {trigger}",
            }

        if trig_enum == FsmTrigger.SET_SPEED_CMD:
            setpoint = payload.get("setpoint_mms")
            if self._fsm.state != SystemState.RUNNING:
                return {
                    "accepted": False,
                    "state": self._fsm.state.value,
                    "arbiter_decision": None,
                    "detail": f"SET_SPEED_CMD ignored: FSM is {self._fsm.state.value}",
                }
            decision = await self._arbiter.evaluate(
                Action.SET_SPEED,
                setpoint,
                origin=origin,
                payload=payload,
            )
            self._last_arbiter_decision = decision
            if decision.permitted:
                if setpoint is not None:
                    self._current_setpoint_mms = int(setpoint)
                await self._bridge.send_action(Action.SET_SPEED, setpoint)
                return {
                    "accepted": True,
                    "state": self._fsm.state.value,
                    "arbiter_decision": decision.model_dump(),
                    "detail": f"Speed set to {setpoint} mm/s",
                }
            return {
                "accepted": False,
                "state": self._fsm.state.value,
                "arbiter_decision": decision.model_dump(),
                "detail": f"Speed change blocked by arbiter: {decision.reason_name}",
            }

        pre_action: Action | None = None
        pre_setpoint: int | None = None
        if self._fsm.state == SystemState.IDLE and trig_enum == FsmTrigger.START_CMD:
            pre_action = Action.START
            pre_setpoint = payload.get("setpoint_mms", 100)
        elif self._fsm.state == SystemState.PAUSED and trig_enum == FsmTrigger.RESUME_CMD:
            pre_action = Action.RESUME
            pre_setpoint = payload.get("setpoint_mms", 100)
        elif self._fsm.state == SystemState.RECOVERING and trig_enum == FsmTrigger.FAULT_CLEARED:
            pre_action = Action.RECOVER

        if pre_action is not None:
            decision = await self._arbiter.evaluate(
                pre_action,
                pre_setpoint,
                origin=origin,
                payload=payload,
            )
            self._last_arbiter_decision = decision
            if not decision.permitted:
                return {
                    "accepted": False,
                    "state": self._fsm.state.value,
                    "arbiter_decision": decision.model_dump(),
                    "detail": f"Action {pre_action.value} blocked by arbiter: {decision.reason_name}",
                }
            self._pre_approved_decision = (pre_action, decision)

        event = FsmEvent(
            trigger=trig_enum,
            origin=origin,
            payload=payload,
            timestamp=time.time(),
        )
        state_changed = await self._fsm.process(event)
        self._pre_approved_decision = None
        if state_changed is None:
            return {
                "accepted": False,
                "state": self._fsm.state.value,
                "arbiter_decision": None,
                "detail": f"Trigger {trig_enum.value} is not permitted from {self._fsm.state.value}",
            }

        decision_dump = (
            self._last_arbiter_decision.model_dump() if self._last_arbiter_decision else None
        )
        return {
            "accepted": True,
            "state": self._fsm.state.value,
            "previous_state": state_changed.previous.value,
            "arbiter_decision": decision_dump,
            "detail": f"Transitioned from {state_changed.previous.value} to {state_changed.current.value}",
        }

    async def feed_sensor(self, reading: SensorReading) -> None:
        """Manually override or supply sensor readings."""
        await self._sensor_source.feed(reading)

    async def submit_action_request(self, req: ActionRequest) -> None:
        """Submit an ActionRequest fulfilling the FsmPort protocol."""
        if req.action == Action.STOP:
            res = await self.submit_event(FsmTrigger.STOP_CMD, origin=req.origin, payload=req.meta)
            decision = self._last_arbiter_decision
            verdict = "ACCEPT" if res.get("accepted") else "REJECT"
            reason = decision.reason_name if decision else None
            await self._decision_bus.publish(
                DecisionEvent(
                    request_id=req.request_id,
                    verdict=verdict,
                    reason_code=reason,
                    mcu_result="ACCEPTED" if verdict == "ACCEPT" else "REJECTED",
                )
            )
        elif req.action == Action.PAUSE:
            res = await self.submit_event(FsmTrigger.PAUSE_CMD, origin=req.origin, payload=req.meta)
            decision = self._last_arbiter_decision
            verdict = "ACCEPT" if res.get("accepted") else "REJECT"
            reason = decision.reason_name if decision else None
            await self._decision_bus.publish(
                DecisionEvent(
                    request_id=req.request_id,
                    verdict=verdict,
                    reason_code=reason,
                    mcu_result="ACCEPTED" if verdict == "ACCEPT" else "REJECTED",
                )
            )
        elif req.action in (Action.START, Action.RESUME, Action.SET_SPEED, Action.RECOVER):
            payload = {
                "request_id": req.request_id,
                "confirm_ttl_ms": req.expires_in_ms,
                "setpoint_mms": req.params.get("setpoint_mms"),
                **req.meta,
            }
            decision = await self._arbiter.evaluate(
                req.action,
                req.params.get("setpoint_mms"),
                origin=req.origin,
                payload=payload,
            )
            self._last_arbiter_decision = decision
            if decision.outcome == "NEED_CONFIRMATION":
                await self._decision_bus.publish(
                    DecisionEvent(
                        request_id=req.request_id,
                        verdict="NEED_CONFIRMATION",
                        reason_code=decision.reason_name,
                    )
                )
            elif decision.permitted:
                await self._decision_bus.publish(
                    DecisionEvent(request_id=req.request_id, verdict="ACCEPT", mcu_result="ACCEPTED")
                )
            else:
                await self._decision_bus.publish(
                    DecisionEvent(
                        request_id=req.request_id,
                        verdict="REJECT",
                        reason_code=decision.reason_name,
                    )
                )

    async def submit(self, req: ActionRequest) -> None:
        """Alias for submit_action_request fulfilling FsmPort protocol."""
        await self.submit_action_request(req)

    async def confirm_action(self, request_id: str, origin: str = "voice") -> dict[str, Any]:
        """Confirm a pending action through Arbiter re-evaluation and execute if permitted."""
        pending = self._arbiter._pending_confirmation
        if not request_id and pending is not None:
            request_id = str(pending.get("decision_id", ""))

        decision = await self._arbiter.confirm_pending(request_id, origin=origin)
        self._last_arbiter_decision = decision

        if decision.permitted:
            act = decision.proposed_action
            s = decision.proposed_setpoint_mms
            if act == Action.START:
                await self._fsm.process(
                    FsmEvent(
                        trigger=FsmTrigger.START_CMD,
                        origin=origin,
                        payload={"setpoint_mms": s or 100},
                        timestamp=time.time(),
                    )
                )
            elif act == Action.RESUME:
                await self._fsm.process(
                    FsmEvent(
                        trigger=FsmTrigger.RESUME_CMD,
                        origin=origin,
                        payload={"setpoint_mms": s or 100},
                        timestamp=time.time(),
                    )
                )
            elif act == Action.SET_SPEED:
                if self._fsm.state == SystemState.RUNNING and s is not None:
                    self._current_setpoint_mms = int(s)
                    await self._bridge.send_action(Action.SET_SPEED, s)
            elif act == Action.RECOVER:
                await self._fsm.process(
                    FsmEvent(
                        trigger=FsmTrigger.VERIFY_CLEARANCE,
                        origin=origin,
                        payload={},
                        timestamp=time.time(),
                    )
                )

            await self._decision_bus.publish(
                DecisionEvent(request_id=request_id, verdict="CONFIRMED", mcu_result="ACCEPTED")
            )
            return {"confirmed": True, "action": act.value, "decision": decision.model_dump()}

        verdict = "EXPIRED" if decision.reason_name == "ERR_EXPIRED" else "REJECT"
        await self._decision_bus.publish(
            DecisionEvent(request_id=request_id, verdict=verdict, reason_code=decision.reason_name)
        )
        return {"confirmed": False, "reason": decision.reason_name, "decision": decision.model_dump()}

    async def cancel_action(self, request_id: str = "", origin: str = "voice") -> dict[str, Any]:
        """Cancel an active pending confirmation by operator voice or HMI command."""
        pending = self._arbiter._pending_confirmation
        if pending is None:
            return {"cancelled": False, "reason": "NO_PENDING_CONFIRMATION"}
        if request_id and str(pending.get("decision_id", "")) != request_id:
            return {"cancelled": False, "reason": "REQUEST_ID_MISMATCH"}

        cancelled_ids = self._arbiter.cancel_pending("OPERATOR_CANCEL")
        for cid in cancelled_ids:
            await self._decision_bus.publish(
                DecisionEvent(
                    request_id=cid,
                    verdict="CANCELLED",
                    reason_code=f"OPERATOR_CANCEL_{origin.upper()}",
                )
            )
        return {"cancelled": bool(cancelled_ids), "request_ids": cancelled_ids}

    async def on_state_changed(self, event: FsmStateChanged) -> None:
        """Called automatically by FSMEngine whenever state transitions."""
        self._last_arbiter_decision = None
        self._bridge.set_fsm_state_for_heartbeat(self._fsm_state_to_int(event.current))

        cancelled_ids = self._arbiter.cancel_pending("STATE_CHANGE")
        for cid in cancelled_ids:
            asyncio.create_task(
                self._decision_bus.publish(
                    DecisionEvent(request_id=cid, verdict="CANCELLED", reason_code="STATE_CHANGE")
                )
            )

        action: Action | None = None
        setpoint: int | None = None

        if event.previous == SystemState.IDLE and event.current == SystemState.RUNNING:
            action = Action.START
            setpoint = event.payload.get("setpoint_mms", 100)
        elif event.previous == SystemState.PAUSED and event.current == SystemState.RUNNING:
            action = Action.RESUME
            setpoint = event.payload.get("setpoint_mms", 100)
        elif event.current == SystemState.PAUSED:
            action = Action.PAUSE
        elif event.current == SystemState.IDLE:
            action = Action.RECOVER if event.previous == SystemState.RECOVERING else Action.STOP
        elif event.current == SystemState.SAFETY_FAULT:
            action = Action.HALT

        if action is None:
            return

        if self._pre_approved_decision is not None and self._pre_approved_decision[0] == action:
            _, decision = self._pre_approved_decision
            self._pre_approved_decision = None
        else:
            decision = await self._arbiter.evaluate(
                action,
                setpoint,
                origin=event.origin,
                payload=event.payload,
            )
        self._last_arbiter_decision = decision

        if decision.permitted:
            if setpoint is not None:
                self._current_setpoint_mms = int(setpoint)
            await self._bridge.send_action(action, setpoint)
            self._logger.info("Dispatched action %s to MCU (decision=PERMITTED)", action)
        else:
            self._logger.warning(
                "Arbiter INHIBITED action %s: code=%s (%s)",
                action,
                decision.reason_code,
                decision.reason_name,
            )

    @staticmethod
    def _fsm_state_to_int(state: SystemState) -> int:
        return {
            SystemState.IDLE: 1,
            SystemState.RUNNING: 2,
            SystemState.PAUSED: 3,
            SystemState.JAMMED: 4,
            SystemState.SAFETY_FAULT: 5,
            SystemState.RECOVERING: 6,
        }.get(state, 1)

    async def _on_bridge_telemetry(self, frame: TelemetryFrame) -> None:
        reading = self._bridge.latest_sensor_reading()
        await self._sensor_source.feed(reading)

    async def _on_bridge_link_lost(self) -> None:
        self._logger.critical("Bridge reported link lost! Forcing SAFETY_FAULT")
        await self._fsm.process(
            FsmEvent(
                trigger=FsmTrigger.LINK_LOST,
                origin="mcu_bridge",
                payload={},
                timestamp=time.time(),
            )
        )

    def set_hmi(self, hmi: HmiPublisher) -> None:
        self._hmi = hmi

    async def _on_bridge_mcu_event(self, ev: McuEventFrame) -> None:
        """Translate unsolicited MCU hardware events into FSM transitions."""
        kind = ev.event_kind
        self._logger.warning("MCU event received: %s (reason=%s)", kind.name, ev.reason)
        if self._hmi is not None:
            self._hmi.publish_event(
                severity="CRITICAL",
                source="mcu",
                description=f"MCU event: {kind.name}" + (f" ({ev.reason})" if ev.reason else ""),
                reason_code=kind.name,
            )
        if kind == McuEventKind.JAM_DETECTED:
            await self._fsm.process(
                FsmEvent(
                    trigger=FsmTrigger.JAM_DETECTED,
                    origin="mcu",
                    payload={"reason": ev.reason, "observed": ev.observed},
                    timestamp=time.time(),
                )
            )
        elif kind == McuEventKind.HARDWARE_ESTOP:
            await self._fsm.process(
                FsmEvent(
                    trigger=FsmTrigger.STOP_CMD,
                    origin="mcu",
                    payload={"event_kind": kind.name, "reason": ev.reason},
                    timestamp=time.time(),
                )
            )
        elif kind in (
            McuEventKind.MOTOR_OVERLOAD,
            McuEventKind.OVERTEMP,
            McuEventKind.HEARTBEAT_TIMEOUT,
            McuEventKind.SAFE_STOP,
            McuEventKind.SENSOR_LOSS,
        ):
            await self._fsm.process(
                FsmEvent(
                    trigger=FsmTrigger.SAFETY_EVENT,
                    origin="mcu",
                    payload={"event_kind": kind.name, "reason": ev.reason},
                    timestamp=time.time(),
                )
            )


class ContinuousPipeline(FsmObserver):
    """Unified runtime connecting STT/CV/UI ingress -> Control -> RingBuffer/SQLite -> TTS/HMI."""

    def __init__(
        self,
        settings: OrchestratorSettings | None = None,
        *,
        event_settings: Settings | None = None,
        db_path: str | Path = ":memory:",
        ring_capacity: int = 1000,
        ipc_dir: str | Path | None = None,
        tts_publisher: TTSPublisher | None = None,
        enable_tts: bool = False,
        hmi_publisher: HmiPublisher | None = None,
        enable_hmi: bool = False,
        slm_config: SlmConfig | None = None,
        slm_client: Any | None = None,
    ) -> None:
        self._settings = settings or OrchestratorSettings()
        self._event_settings = event_settings
        self._dev_mode = event_settings.dev_mode if event_settings is not None else False
        resolved_db = event_settings.db_path if event_settings is not None else db_path
        journal_limit = (
            event_settings.db_journal_size_limit_bytes
            if event_settings is not None
            else 4_194_304
        )
        self._db = Database(resolved_db, journal_size_limit_bytes=journal_limit)
        self._ring_capacity = (
            event_settings.ring_capacity if event_settings is not None else ring_capacity
        )
        self._ipc_dir = (
            event_settings.ipc_dir
            if event_settings is not None
            else (Path(ipc_dir).expanduser() if ipc_dir is not None else None)
        )
        self._repo: TelemetryRepository | None = None
        self._persistence_worker: HalfSyncHalfAsyncPersistenceWorker | None = None
        self._ring_buffer: TelemetryRingBuffer | None = None
        self._router: EventRouter | None = None

        self._control = OrchestratorPipeline(self._settings)
        if tts_publisher is not None:
            self._tts = tts_publisher
        else:
            tts_endpoint = (
                TTSEndpoints.default(self._ipc_dir).tts_pull
                if self._ipc_dir is not None
                else None
            )
            self._tts = TTSPublisher(
                endpoint=tts_endpoint,
                ipc_dir=self._ipc_dir,
                enabled=enable_tts or self._ipc_dir is not None,
            )

        if hmi_publisher is not None:
            self._hmi = hmi_publisher
        else:
            hmi_endpoint = (
                HmiEndpoints.default(self._ipc_dir).hmi_pub
                if self._ipc_dir is not None
                else None
            )
            self._hmi = HmiPublisher(
                endpoint=hmi_endpoint,
                ipc_dir=self._ipc_dir,
                enabled=enable_hmi or self._ipc_dir is not None,
            )

        self._control.set_hmi(self._hmi)

        self._tts.set_on_request(self._on_tts_spoken)
        self._mic_enabled: bool = True

        self._slm_config = slm_config or SlmConfig.default()
        self._slm_client = slm_client
        self._slm_speaker = PipelineSpeaker(LOGGER.getChild("speaker"), tts=self._tts)
        self._slm_sink = PipelineSlmSink(
            LOGGER.getChild("slm_sink"),
            on_publish=self._on_slm_event,
        )
        self._slm_service: SlmService | None = None

        self._running = False
        self._event_seq = 0
        self._started_mono = 0.0
        self._last_hmi_telemetry_mono = 0.0
        self._diagnostics_task: asyncio.Task[None] | None = None
        self._cv_frame_task: asyncio.Task[None] | None = None
        self._cv_sub_task: asyncio.Task[None] | None = None
        self._cv_coordinator: CvCoordinator | None = None
        self._cv_lifecycle_lock = asyncio.Lock()
        self._cv_lifecycle_tasks: set[asyncio.Task[None]] = set()
        self._cv_activation_pending = False
        self._cv_monitor_pending = False
        self._defect_min_confidence = 0.80
        self._latest_slm_state = "DISABLED"
        self._latest_ambient_temp_c: float | None = None

    @property
    def slm(self) -> SlmService | None:
        return self._slm_service

    @property
    def slm_speaker(self) -> PipelineSpeaker:
        return self._slm_speaker

    @property
    def control(self) -> OrchestratorPipeline:
        return self._control

    @property
    def ring_buffer(self) -> TelemetryRingBuffer | None:
        return self._ring_buffer

    @property
    def router(self) -> EventRouter | None:
        return self._router

    @property
    def persistence_worker(self) -> HalfSyncHalfAsyncPersistenceWorker | None:
        return self._persistence_worker

    @property
    def tts(self) -> TTSPublisher:
        return self._tts

    @property
    def hmi(self) -> HmiPublisher:
        return self._hmi

    async def start(self) -> None:
        """Start persistence, ring buffer, control pipeline, TTS publisher, and optional ZMQ router."""
        if self._running:
            return
        self._running = True

        if self._dev_mode:
            LOGGER.info("DEV_MODE=True: SQLite persistence disabled (in-memory ring buffer only)")
        else:
            self._repo = TelemetryRepository(self._db)
            await self._repo.initialize()

            if self._event_settings is not None:
                free_bytes = self._repo.free_bytes()
                if (
                    self._event_settings.min_free_bytes > 0
                    and free_bytes is not None
                    and free_bytes < self._event_settings.min_free_bytes
                ):
                    await self._repo.close()
                    self._running = False
                    raise RuntimeError(
                        f"Insufficient free space for {self._event_settings.db_path}: "
                        f"{free_bytes} bytes available, {self._event_settings.min_free_bytes} required"
                    )
                self._persistence_worker = HalfSyncHalfAsyncPersistenceWorker(
                    self._repo,
                    queue_capacity=self._event_settings.persistence_queue_capacity,
                    batch_size=self._event_settings.batch_size,
                    flush_interval=self._event_settings.flush_interval,
                    max_retries=self._event_settings.max_retries,
                    persist_event_types=self._event_settings.persist_event_types,
                    retention=self._event_settings.retention,
                    min_free_bytes=self._event_settings.min_free_bytes,
                )
            else:
                self._persistence_worker = HalfSyncHalfAsyncPersistenceWorker(self._repo)
            await self._persistence_worker.start()

        self._ring_buffer = TelemetryRingBuffer(
            capacity=self._ring_capacity,
            persistence=self._persistence_worker,
        )

        # Chain MCU telemetry listener -> sensor source + ring buffer
        orig_listener = self._control.bridge._telemetry_listener

        async def _combined_telemetry(frame: TelemetryFrame) -> None:
            if orig_listener is not None:
                await orig_listener(frame)
            await self._on_control_telemetry(frame)

        self._control.bridge._telemetry_listener = _combined_telemetry

        # Observe FSM transitions for audit logging and TTS feedback
        self._control.fsm.add_observer(self)

        self._tts.start()
        self._hmi.start()
        self._started_mono = time.monotonic()
        await self._control.start()

        self._slm_service = SlmService(
            cfg=self._slm_config,
            fsm=self._control,
            bus=self._control.decision_bus,
            speaker=self._slm_speaker,
            sink=self._slm_sink,
            client=self._slm_client,
            telemetry_provider=self._control.latest_telemetry_dict,
        )
        await self._slm_service.initialize()
        if self._slm_service.supervisor is not None:
            self._latest_slm_state = self._slm_service.supervisor.status.state
        else:
            self._latest_slm_state = "DISABLED"

        if self._ipc_dir is not None:
            max_bytes = (
                self._event_settings.max_message_bytes
                if self._event_settings is not None
                else 1_048_576
            )
            self._router = EventRouter(
                self,
                endpoints=RouterEndpoints.default(self._ipc_dir),
                max_message_bytes=max_bytes,
            )
            await self._router.start()

        if self._hmi.enabled:
            self._hmi.publish_state(
                self._control.fsm_state,
                origin="system",
                reason="startup",
            )
            self._hmi.publish_voice_status(mic_active=True, listening=True)
            self._diagnostics_task = asyncio.create_task(
                self._diagnostics_loop(),
                name="eaa-hmi-diagnostics",
            )
            if self._ipc_dir is not None:
                self._cv_frame_task = asyncio.create_task(
                    self._cv_frame_loop(),
                    name="eaa-cv-frame-forwarder",
                )

        if self._db is not None and (
            self._ipc_dir is not None or os.environ.get("EAA_CV_ENABLED") == "1"
        ):
            self._cv_coordinator = CvCoordinator(
                store=CvInspectionStore(self._db),
                arbiter=self._control.arbiter,
                endpoints=CvEndpoints.default(self._ipc_dir),
                get_fsm_state=lambda: self._control.fsm_state,
                dispatch_pause=self._cv_dispatch_pause,
                dispatch_resume=self._cv_dispatch_resume,
                publish_hmi=self._cv_publish_hmi,
            )
            self._cv_sub_task = asyncio.create_task(
                self._cv_pub_loop(),
                name="eaa-cv-pub-sub",
            )
            self._schedule_cv_lifecycle(self._control.fsm_state, "system")

        LOGGER.info("ContinuousPipeline started (ipc_dir=%s)", self._ipc_dir)

    async def stop(self) -> None:
        """Stop all subsystems cleanly."""
        if not self._running:
            return
        self._running = False

        if self._cv_sub_task is not None:
            self._cv_sub_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._cv_sub_task
            self._cv_sub_task = None
        if self._cv_lifecycle_tasks:
            await asyncio.gather(*tuple(self._cv_lifecycle_tasks), return_exceptions=True)
        if self._cv_coordinator is not None:
            result = await self._cv_coordinator.deactivate(disarm=True)
            if not result.get("ok"):
                LOGGER.error("Failed to deactivate CV during orchestrator shutdown: %s", result)
            self._cv_coordinator.invalidate_token("orchestrator_stop")
            self._cv_coordinator = None

        if self._cv_frame_task is not None:
            self._cv_frame_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._cv_frame_task
            self._cv_frame_task = None

        if self._diagnostics_task is not None:
            self._diagnostics_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._diagnostics_task
            self._diagnostics_task = None

        if self._slm_service is not None:
            await self._slm_service.stop()
            self._slm_service = None

        if self._router is not None:
            await self._router.stop()
            self._router = None
        await self._control.stop()
        self._hmi.close()
        self._tts.close()
        if self._persistence_worker is not None:
            await self._persistence_worker.stop()
        if self._repo is not None:
            await self._repo.close()
        LOGGER.info("ContinuousPipeline stopped")

    async def push(self, envelope: EventEnvelope | UtteranceUnmatched | Any) -> None:
        """EventSink entry point invoked by EventRouter or directly by tests."""
        if isinstance(envelope, UtteranceUnmatched):
            if self._slm_service is not None:
                await self._slm_service.on_unmatched(envelope)
            return

        payload = envelope.payload
        source = (
            envelope.source.value if hasattr(envelope.source, "value") else str(envelope.source)
        )
        event_type = (
            envelope.event_type.value
            if hasattr(envelope.event_type, "value")
            else str(envelope.event_type)
        )

        if event_type == "stt.unmatched" or isinstance(payload, UtteranceUnmatched):
            if isinstance(payload, UtteranceUnmatched):
                unmatched_ev = payload
            elif isinstance(payload, dict):
                unmatched_ev = UtteranceUnmatched.model_validate(payload)
            else:
                unmatched_ev = UtteranceUnmatched(
                    event_id=envelope.event_id,
                    text=str(getattr(payload, "text", "")),
                    ingested_mono_ns=int(getattr(payload, "ingested_mono_ns", time.monotonic_ns())),
                    wake_confirmed=bool(getattr(payload, "wake_confirmed", True)),
                    asr_confidence=getattr(payload, "asr_confidence", None),
                )
            if self._slm_service is not None:
                await self._slm_service.on_unmatched(unmatched_ev)
            # Rule 8.2: NEVER persist or add stt.unmatched to ring buffer
            return

        if isinstance(payload, UICommandPayload):
            action_name = payload.action.lower()
            if action_name == "confirm":
                req_id = str(payload.parameters.get("request_id", ""))
                res = await self._control.confirm_action(req_id, origin="ui")
                self._hmi.publish_event(
                    severity="INFO" if res.get("confirmed") else "WARN",
                    source="operator",
                    description=(
                        f"HMI confirmed pending action: {res.get('action')}"
                        if res.get("confirmed")
                        else f"HMI confirmation failed: {res.get('reason')}"
                    ),
                    reason_code=str(res.get("reason") or "CONFIRMED"),
                )
            elif action_name in ("mic_on", "mic_off"):
                self._mic_enabled = action_name == "mic_on"
                self._hmi.publish_voice_status(
                    mic_active=self._mic_enabled,
                    listening=False,
                    noise_floor_dba=None,
                )
                self._hmi.publish_event(
                    severity="INFO",
                    source="operator",
                    description=f"Operator turned microphone {'ON' if self._mic_enabled else 'OFF'}",
                )
            elif action_name == "cancel":
                req_id = str(payload.parameters.get("request_id", ""))
                res = await self._control.cancel_action(req_id, origin="ui")
                if res.get("cancelled"):
                    self._tts.speak("Cancelled.", priority=TTSPriority.NORMAL)
                self._hmi.publish_event(
                    severity="INFO",
                    source="operator",
                    description=(
                        "HMI cancelled pending action."
                        if res.get("cancelled")
                        else "HMI cancel requested with no pending confirmation."
                    ),
                    reason_code="OPERATOR_CANCEL" if res.get("cancelled") else "NO_PENDING",
                )
            elif action_name == "update_calibration":
                self._apply_hmi_calibration(payload.parameters)
            elif action_name == "test_mic":
                self._hmi.publish_voice_status(mic_active=True, listening=True)
                self._hmi.publish_event(
                    severity="INFO",
                    source="voice",
                    description="Microphone test acknowledged by orchestrator.",
                )
            elif action_name in (
                "check_updates",
                "install_update",
                "rollback_update",
                "cloud_sync_now",
            ):
                self._hmi.publish_event(
                    severity="INFO",
                    source="system",
                    description=f"HMI request '{action_name}' acknowledged (deferred to Project B / OTA).",
                    payload=dict(payload.parameters),
                )
            else:
                if self._slm_service is not None:
                    self._slm_service.on_matched_command()
                trigger = _ACTION_TO_TRIGGER.get(action_name)
                if trigger is not None:
                    res = await self._control.submit_event(
                        trigger=trigger,
                        origin=source,
                        payload=dict(payload.parameters),
                    )
                    self._announce_if_denied(res)
                else:
                    LOGGER.warning("Unknown UI action received: %s", payload.action)

        elif isinstance(payload, IntentPayload):
            if payload.intent == "__voice_status__":
                if not self._mic_enabled:
                    self._hmi.publish_voice_status(
                        mic_active=False,
                        listening=False,
                        noise_floor_dba=None,
                    )
                    return
                nf = payload.parameters.get("noise_floor_dba")
                self._hmi.publish_voice_status(
                    mic_active=bool(payload.parameters.get("mic_active", True)),
                    listening=bool(payload.parameters.get("listening", True)),
                    noise_floor_dba=float(nf) if isinstance(nf, (int, float)) else None,
                )
                return
            if not self._mic_enabled:
                return
            self._hmi.publish_voice(
                speaker="operator",
                text=payload.transcript,
                intent=payload.intent,
                confidence=payload.confidence,
            )
            if payload.intent.lower() == "unknown_intent":
                if self._slm_service is not None and self._slm_config.enabled:
                    unmatched_ev = UtteranceUnmatched(
                        event_id=envelope.event_id,
                        text=payload.transcript,
                        ingested_mono_ns=time.monotonic_ns(),
                        wake_confirmed=True,
                        asr_confidence=payload.confidence,
                    )
                    await self._slm_service.on_unmatched(unmatched_ev)
                else:
                    self._hmi.publish_voice(
                        speaker="assistant",
                        text="Unknown command.",
                    )
                # Rule 8.2: Never persist or forward unmatched utterance transcripts
                return
            await self._handle_voice_intent(envelope, payload)

        elif isinstance(payload, CVFramePayload):
            self._hmi.publish_inspection(payload, event_id=envelope.event_id)
            if payload.jam_suspected:
                LOGGER.warning("CV detected jam! Triggering JAM_DETECTED")
                self._hmi.publish_event(
                    event_id=envelope.event_id,
                    severity="WARN",
                    source="camera",
                    description=(
                        f"Jam suspected on {payload.camera_id} "
                        f"(confidence {payload.confidence * 100:.0f}%)"
                    ),
                    reason_code="JAM_DETECTED",
                    snapshot=True,
                )
                await self._control.submit_event(
                    trigger=FsmTrigger.JAM_DETECTED,
                    origin="cv",
                    payload={"confidence": payload.confidence, "camera_id": payload.camera_id},
                )

        elif isinstance(payload, SensorSnapshotPayload):
            if payload.ambient_temp_c is not None:
                self._latest_ambient_temp_c = payload.ambient_temp_c
            reading = SensorReading(
                estop_closed=payload.estop_circuit_closed,
                pe_clear=payload.optical_curtain_clear,
                hb_valid=True,
                fault_latched=False,
                motor_enabled=True,
                sensors_ok=True,
                motor_current_ma=payload.motor_current_amp * 1000.0,
                conveyor_speed_mms=payload.conveyor_speed_mms,
                infrared_temp_celsius=payload.infrared_temp_celsius,
                sensor_timestamp_ms=payload.sensor_timestamp_ms,
                link_state="UP",
                last_frame_age_ms=0.0,
            )
            await self._control.feed_sensor(reading)

        if self._ring_buffer is not None and not (
            self._control.fsm_state == SystemState.IDLE
            and isinstance(payload, (SensorSnapshotPayload, CVFramePayload))
        ):
            await self._ring_buffer.push(envelope)

    async def _handle_voice_intent(
        self, envelope: EventEnvelope, payload: IntentPayload
    ) -> None:
        """Route canonical STT intents (including speed adjust, confirm/cancel, and status query)."""
        intent_key = payload.intent.lower()

        if intent_key in ("confirm", "cmd_confirm"):
            req_id = ""
            parts = payload.transcript.strip().split()
            if len(parts) > 1 and parts[-1].lower() not in {
                "confirm",
                "command",
                "yes",
                "action",
                "it",
                "please",
            }:
                req_id = parts[-1]
            res = await self._control.confirm_action(req_id, origin="voice")
            self._hmi.publish_event(
                severity="INFO" if res.get("confirmed") else "WARN",
                source="voice",
                description=(
                    f"Voice confirmed pending action: {res.get('action')}"
                    if res.get("confirmed")
                    else f"Voice confirmation rejected: {res.get('reason')}"
                ),
                reason_code=str(res.get("reason") or "CONFIRMED"),
            )
            return

        if intent_key in ("cancel", "cmd_cancel"):
            req_id = ""
            parts = payload.transcript.strip().split()
            if len(parts) > 1 and parts[-1].lower() not in {
                "cancel",
                "command",
                "action",
                "it",
                "please",
            }:
                req_id = parts[-1]
            res = await self._control.cancel_action(req_id, origin="voice")
            if res.get("cancelled"):
                self._tts.speak("Cancelled.", priority=TTSPriority.NORMAL)
            self._hmi.publish_event(
                severity="INFO",
                source="voice",
                description=(
                    "Voice cancelled pending action."
                    if res.get("cancelled")
                    else "Voice cancel ignored (no pending confirmation)."
                ),
                reason_code="OPERATOR_CANCEL" if res.get("cancelled") else "NO_PENDING",
            )
            return

        if self._slm_service is not None:
            self._slm_service.on_matched_command()

        if intent_key == "query_status":
            text, priority, preempt = format_status_speech(
                self._control.fsm_state,
                self._control.bridge.latest_telemetry,
            )
            self._tts.speak(text, priority=priority, preempt=preempt)
            return

        if intent_key == "unknown_intent":
            LOGGER.debug("Ignoring UNKNOWN_INTENT transcript=%r", payload.transcript)
            return

        event_payload: dict[str, Any] = {
            "confidence": payload.confidence,
            "transcript": payload.transcript,
        }
        age_ms = max(0, int((time.time() - envelope.event_time) * 1000))
        event_payload["intent_age_ms"] = age_ms

        if intent_key == "cmd_adjust_speed":
            delta = payload.parameters.get("delta", 0)
            telem = self._control.bridge.latest_telemetry
            if self._control.current_setpoint_mms is not None:
                current_speed = self._control.current_setpoint_mms
            elif telem is not None:
                current_speed = int(telem.speed_mms)
            else:
                current_speed = 100
            target_speed = current_speed + int(delta)
            event_payload["setpoint_mms"] = target_speed
            res = await self._control.submit_event(
                trigger=FsmTrigger.SET_SPEED_CMD,
                origin="stt",
                payload=event_payload,
            )
            if res.get("accepted"):
                self._tts.speak(
                    f"Belt speed set to {target_speed} millimeters per second.",
                    priority=TTSPriority.NORMAL,
                )
            else:
                self._announce_if_denied(res)
            return

        trigger = _ACTION_TO_TRIGGER.get(intent_key)
        if trigger is None:
            LOGGER.warning("Unmapped STT intent received: %s", payload.intent)
            return

        if trigger == FsmTrigger.SET_SPEED_CMD:
            target = payload.parameters.get("setpoint_mms", payload.parameters.get("target"))
            if target is not None:
                event_payload["setpoint_mms"] = int(target)

        res = await self._control.submit_event(
            trigger=trigger,
            origin="stt",
            payload=event_payload,
        )
        if trigger == FsmTrigger.SET_SPEED_CMD and res.get("accepted"):
            sp = event_payload.get("setpoint_mms")
            self._tts.speak(
                f"Belt speed set to {sp} millimeters per second.",
                priority=TTSPriority.NORMAL,
            )
        else:
            self._announce_if_denied(res)

    def _announce_if_denied(self, result: dict[str, Any]) -> None:
        decision_dict = result.get("arbiter_decision")
        if isinstance(decision_dict, dict) and decision_dict.get("permitted") is False:
            decision = ArbiterDecision.model_validate(decision_dict)
            text, priority, preempt = format_arbiter_denial_speech(decision)
            self._tts.speak(text, priority=priority, preempt=preempt)
            self._hmi.publish_event(
                severity="WARN",
                source="system",
                description=(
                    f"Safety Arbiter blocked {decision.proposed_action.value}: "
                    f"{decision.reason_name}"
                ),
                reason_code=decision.reason_name,
                payload=decision_dict,
            )

    def _apply_hmi_calibration(self, params: dict[str, Any]) -> None:
        """Apply live calibration updates pushed by hmi-web Settings screen."""
        changes: list[str] = []
        voice_conf = params.get("voice_min_confidence")
        if isinstance(voice_conf, (int, float)) and 0.0 <= float(voice_conf) <= 1.0:
            self._control.arbiter._min_stt_confidence = float(voice_conf)
            changes.append(f"voice_min_confidence={float(voice_conf):.2f}")

        defect_conf = params.get("defect_min_confidence")
        if isinstance(defect_conf, (int, float)) and 0.0 <= float(defect_conf) <= 1.0:
            self._defect_min_confidence = float(defect_conf)
            changes.append(f"defect_min_confidence={float(defect_conf):.2f}")

        tts_enabled = params.get("tts_enabled")
        if isinstance(tts_enabled, bool):
            self._tts.set_enabled(tts_enabled)
            changes.append(f"tts_enabled={tts_enabled}")

        summary = ", ".join(changes) if changes else "no changes"
        LOGGER.info("Applied HMI calibration: %s", summary)
        self._hmi.publish_event(
            severity="INFO",
            source="system",
            description=f"Calibration updated: {summary}",
            payload={k: v for k, v in params.items() if k in {
                "voice_min_confidence",
                "defect_min_confidence",
                "tts_enabled",
            }},
        )

    def _on_tts_spoken(self, req: TTSRequestPayload) -> None:
        """Mirror assistant spoken replies to hmi.voice dialogue stream."""
        self._hmi.publish_voice(speaker="assistant", text=req.text)

    def _on_slm_event(self, payload: Any) -> None:
        """Track SLM health state and emit privacy-safe slm.status/slm.result HMI events."""
        event_type = getattr(payload, "event_type", "")
        if event_type == "slm.status":
            state = str(getattr(payload, "state", "DISABLED"))
            reason = str(getattr(payload, "reason", ""))
            self._latest_slm_state = state
            self._hmi.publish_event(
                severity="WARN" if state in ("DEGRADED", "DOWN") else "INFO",
                source="system",
                description=f"SLM status changed to {state} ({reason})",
                reason_code=reason or None,
            )
        elif event_type == "slm.result":
            # Privacy Rule 8.2: SlmResult contains structured metadata only (no raw transcript).
            outcome = str(getattr(payload, "outcome", ""))
            label = getattr(payload, "label", None)
            action = getattr(payload, "action", None)
            self._hmi.publish_event(
                severity="INFO",
                source="voice",
                description=f"SLM fallback classified intent: label={label}, outcome={outcome}",
                reason_code=outcome or None,
                payload={"label": label, "action": action, "outcome": outcome},
            )

    async def _diagnostics_loop(self) -> None:
        """Publish host/bridge/MCU diagnostics and current FSM state to HMI at 1 Hz."""
        while self._running:
            self._hmi.publish_state(
                self._control.fsm_state,
                origin="system",
                reason="sync",
            )
            self._hmi.publish_diagnostics(
                self._control.bridge_health,
                self._control.bridge.latest_telemetry,
                settings=self._settings,
                slm_state=self._latest_slm_state,
                tts_enabled=self._tts.enabled,
                uptime_s=max(0.0, time.monotonic() - self._started_mono),
            )
            await asyncio.sleep(1.0)

    async def _cv_frame_loop(self) -> None:
        """Receive [meta_json, jpeg_bytes] on cv_frame.pull and forward to hmi.frame."""
        endpoint = HmiEndpoints.default(self._ipc_dir).cv_frame_pull
        if not endpoint:
            return
        if endpoint.startswith("ipc://"):
            Path(endpoint[len("ipc://") :]).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        ctx = zmq.asyncio.Context()
        sock = ctx.socket(zmq.PULL)
        sock.setsockopt(zmq.LINGER, 0)
        sock.setsockopt(zmq.RCVHWM, 4)
        sock.bind(endpoint)
        LOGGER.info("Camera frame forwarder listening on %s", endpoint)
        try:
            while self._running:
                try:
                    parts = await sock.recv_multipart()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(0.1)
                    continue
                if len(parts) < 2:
                    continue
                try:
                    meta = json.loads(parts[0].decode("utf-8"))
                    if isinstance(meta, dict):
                        self._hmi.publish_frame(meta, parts[1])
                except (UnicodeDecodeError, ValueError):
                    continue
        finally:
            sock.close(linger=0)
            ctx.term()

    async def _cv_dispatch_pause(self, event_id: str, inspection_id: str) -> bool:
        result = await self._control.handle_event(
            FsmEvent(
                trigger=FsmTrigger.PAUSE_CMD,
                origin="cv",
                payload={"event_id": event_id, "inspection_id": inspection_id},
                timestamp=time.time(),
            )
        )
        return result.state_changed is not None

    async def _cv_dispatch_resume(self, event_id: str, inspection_id: str, session_id: str) -> bool:
        payload = {
            "event_id": event_id,
            "inspection_id": inspection_id,
            "session_id": session_id,
            "inspecting": self._control.fsm_state == SystemState.PAUSED,
            "replayed": False,
        }
        decision = await self._control.arbiter.evaluate(
            Action.RESUME,
            origin="cv",
            payload=payload,
        )
        if not decision.permitted:
            LOGGER.warning(
                "CV RESUME blocked by arbiter before FSM transition: %s",
                decision.reason_name,
            )
            return False
        self._control._pre_approved_decision = (Action.RESUME, decision)
        result = await self._control.handle_event(
            FsmEvent(
                trigger=FsmTrigger.RESUME_CMD,
                origin="cv",
                payload=payload,
                timestamp=time.time(),
            )
        )
        return result.state_changed is not None

    async def _cv_publish_hmi(self, payload: dict[str, Any]) -> None:
        if self._hmi.enabled:
            self._hmi.publish(TOPIC_HMI_INSPECTION, payload)

    async def _activate_cv(self) -> None:
        async with self._cv_lifecycle_lock:
            coordinator = self._cv_coordinator
            if (
                coordinator is None
                or not self._running
                or self._control.fsm_state != SystemState.RUNNING
            ):
                return
            self._cv_activation_pending = True
            self._cv_monitor_pending = False
            result = await coordinator.activate()
            if result.get("ok"):
                self._cv_activation_pending = False
            else:
                LOGGER.error("Failed to activate CV while conveyor is RUNNING: %s", result)

    async def _monitor_cv(self, expected_state: SystemState) -> None:
        async with self._cv_lifecycle_lock:
            coordinator = self._cv_coordinator
            if (
                coordinator is None
                or not self._running
                or self._control.fsm_state != expected_state
            ):
                return
            self._cv_activation_pending = False
            self._cv_monitor_pending = True
            stopped = await coordinator.deactivate(disarm=False)
            if not stopped.get("ok"):
                LOGGER.error(
                    "Failed to stop CV inspection in state %s: %s",
                    expected_state.value,
                    stopped,
                )
                return
            result = await coordinator.monitor()
            if result.get("ok"):
                self._cv_monitor_pending = False
            else:
                LOGGER.error(
                    "Failed to keep CV monitoring in state %s: %s",
                    expected_state.value,
                    result,
                )

    async def _run_cv_lifecycle(self, state: SystemState, origin: str) -> None:
        if state == SystemState.RUNNING:
            await self._activate_cv()
        elif state == SystemState.PAUSED and origin == "cv":
            self._cv_activation_pending = False
            self._cv_monitor_pending = False
        else:
            await self._monitor_cv(state)

    def _schedule_cv_lifecycle(self, state: SystemState, origin: str) -> None:
        task = asyncio.create_task(
            self._run_cv_lifecycle(state, origin),
            name=f"eaa-cv-lifecycle-{state.value}",
        )
        self._cv_lifecycle_tasks.add(task)
        task.add_done_callback(self._on_cv_lifecycle_done)

    def _on_cv_lifecycle_done(self, task: asyncio.Task[None]) -> None:
        self._cv_lifecycle_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOGGER.error(
                "CV lifecycle transition task failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _cv_pub_loop(self) -> None:
        """Subscribe to cv's cv.pub (cv.stop_request, cv.inspection, cv.health)."""
        if self._cv_coordinator is None:
            return
        endpoint = CvEndpoints.default(self._ipc_dir).cv_pub
        ctx = zmq.asyncio.Context()
        sock = ctx.socket(zmq.SUB)
        sock.setsockopt(zmq.LINGER, 0)
        for topic in (TOPIC_CV_STOP_REQUEST, TOPIC_CV_INSPECTION, TOPIC_CV_HEALTH):
            sock.setsockopt_string(zmq.SUBSCRIBE, topic)
        sock.connect(endpoint)
        LOGGER.info("CV subscriber connected to %s", endpoint)
        try:
            while self._running:
                try:
                    parts = await sock.recv_multipart()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(0.1)
                    continue
                if len(parts) < 2:
                    continue
                try:
                    topic = parts[0].decode("utf-8")
                    payload = json.loads(parts[1].decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(payload, dict):
                    await self._cv_coordinator.handle_cv_message(
                        topic,
                        payload,
                        received_mono=time.monotonic(),
                    )
                    if topic == TOPIC_CV_HEALTH:
                        if self._hmi.enabled:
                            self._hmi.publish(
                                TOPIC_HMI_CV_DETECTION,
                                {
                                    "ts": payload.get("ts", time.time()),
                                    "model_id": payload.get("model_id"),
                                    "inference_active": payload.get("inference_active", False),
                                    "inference_ms": payload.get("inference_ms"),
                                    "detections": payload.get("detections", []),
                                },
                            )
                        current_state = self._control.fsm_state
                        inspection_active = current_state == SystemState.RUNNING or (
                            current_state == SystemState.PAUSED
                            and self._cv_coordinator.active_token is not None
                        )
                        session_mismatch = (
                            payload.get("session_id") != self._cv_coordinator.session_id
                        )
                        if inspection_active and (
                            session_mismatch
                            or self._cv_activation_pending
                            or not payload.get("armed")
                            or not payload.get("running")
                        ):
                            self._cv_activation_pending = True
                            await self._activate_cv()
                        elif not inspection_active and (
                            session_mismatch
                            or self._cv_monitor_pending
                            or not payload.get("armed")
                            or payload.get("running")
                        ):
                            self._cv_monitor_pending = True
                            await self._monitor_cv(current_state)
        finally:
            sock.close(linger=0)
            ctx.term()

    async def _on_control_telemetry(self, frame: TelemetryFrame) -> None:
        """Convert 20Hz B-03 TelemetryFrame into EventEnvelope for ring buffer and <=10Hz HMI feed."""
        now_mono = time.monotonic()
        if self._hmi.enabled and (now_mono - self._last_hmi_telemetry_mono) >= 0.1:
            self._last_hmi_telemetry_mono = now_mono
            self._hmi.publish_telemetry(
                frame,
                setpoint_mms=self._control.current_setpoint_mms,
                max_current_ma=self._settings.max_current_ma,
                max_temp_c=self._settings.max_temp_celsius,
                ambient_temp_c=self._latest_ambient_temp_c,
            )

        if self._ring_buffer is None or self._control.fsm_state == SystemState.IDLE:
            return
        self._event_seq += 1
        now = time.time()
        flags = frame.flags
        snapshot = SensorSnapshotPayload(
            motor_current_amp=float(frame.current_ma) / 1000.0,
            infrared_temp_celsius=float(frame.temp_c10) / 10.0,
            conveyor_speed_mms=float(frame.speed_mms),
            optical_curtain_clear=bool(flags & 0x02),
            estop_circuit_closed=bool(flags & 0x01),
            sensor_timestamp_ms=frame.tick_ms,
        )
        envelope = EventEnvelope(
            schema_version=1,
            event_id=uuid.uuid4().hex,
            event_type=EventType.SENSOR_SNAPSHOT,
            source=EventSource.SENSOR,
            topic=TOPIC_SENSOR_SNAPSHOT,
            sequence=self._event_seq,
            event_time=now,
            ingested_at=now,
            payload=snapshot,
        )
        await self._ring_buffer.push(envelope)

    async def on_state_changed(self, change: FsmStateChanged) -> None:
        """Persist FSM state transitions to SQLite, broadcast to HMI, and emit spoken feedback."""
        decision = self._control._last_arbiter_decision
        if decision is not None and not decision.permitted:
            # Arbiter inhibited the actuation; _announce_if_denied announces the rejection.
            pass
        else:
            speech = format_transition_speech(change)
            if speech is not None:
                text, priority, preempt = speech
                self._tts.speak(text, priority=priority, preempt=preempt)

        self._hmi.publish_state(
            change.current,
            previous=change.previous,
            trigger=change.trigger.value,
            origin=change.origin,
            reason=decision.reason_name if decision is not None else None,
        )
        if self._cv_coordinator is not None and change.current in (
            SystemState.SAFETY_FAULT,
            SystemState.IDLE,
            SystemState.JAMMED,
        ):
            self._cv_coordinator.invalidate_token(f"fsm_{change.current.value}")
        if self._cv_coordinator is not None:
            if change.current == SystemState.RUNNING:
                self._cv_activation_pending = True
                self._cv_monitor_pending = False
            elif change.current == SystemState.PAUSED and change.origin == "cv":
                self._cv_activation_pending = False
                self._cv_monitor_pending = False
            else:
                self._cv_activation_pending = False
                self._cv_monitor_pending = True
            self._schedule_cv_lifecycle(change.current, change.origin)
        severity = (
            "CRITICAL"
            if change.current in (SystemState.SAFETY_FAULT, SystemState.JAMMED)
            else "INFO"
        )
        self._hmi.publish_event(
            severity=severity,
            source="system",
            description=(
                f"State transition {change.previous.value.upper()} -> "
                f"{change.current.value.upper()} "
                f"(trigger {change.trigger.value}, origin {change.origin})"
            ),
            reason_code=decision.reason_name if decision is not None else None,
            payload={
                "trigger": change.trigger.value,
                "origin": change.origin,
                "previous_state": change.previous.value,
                "current_state": change.current.value,
            },
        )

        if self._persistence_worker is None:
            return

        self._event_seq += 1
        now = time.time()
        audit_payload = UICommandPayload(
            action=f"transition:{change.previous.value}->{change.current.value}",
            parameters={
                "trigger": change.trigger.value,
                "origin": change.origin,
                "previous_state": change.previous.value,
                "current_state": change.current.value,
            },
        )
        envelope = EventEnvelope(
            schema_version=1,
            event_id=uuid.uuid4().hex,
            event_type=EventType.UI_COMMAND,
            source=EventSource.SYSTEM,
            topic=TOPIC_UI_COMMAND,
            sequence=self._event_seq,
            event_time=now,
            ingested_at=now,
            payload=audit_payload,
        )
        await self._persistence_worker.submit(envelope)


def _format_event_time(value: float | None) -> str:
    """Render an event timestamp as UTC, or ``n/a`` when no event has arrived."""
    if value is None:
        return "n/a"
    rendered = datetime.fromtimestamp(value, tz=UTC).isoformat(timespec="milliseconds")
    return rendered.replace("+00:00", "Z")


def _install_signal_handlers(stop_event: asyncio.Event) -> list[signal.Signals]:
    installed: list[signal.Signals] = []
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            pass
    return installed


def _remove_signal_handlers(signals_list: list[signal.Signals]) -> None:
    loop = asyncio.get_running_loop()
    for sig in signals_list:
        try:
            loop.remove_signal_handler(sig)
        except (NotImplementedError, RuntimeError):
            pass


def _format_stats(
    title: str,
    router_stats: RouterStats,
    ring_stats: RingBufferStats,
    persistence_stats: PersistenceStats,
) -> str:
    """Format the three module stat snapshots as one readable, grouped block."""
    return "\n".join(
        (
            title,
            (
                "  router       "
                f"received={router_stats.received}  emitted={router_stats.emitted}  "
                f"invalid={router_stats.invalid}  oversized={router_stats.oversized}  "
                f"unknown_topic={router_stats.unknown_topic}"
            ),
            (
                "               "
                f"handler_errors={router_stats.handler_errors}  "
                f"socket_errors={router_stats.socket_errors}  "
                f"sink_errors={router_stats.sink_errors}  "
                f"last_event_at={_format_event_time(router_stats.last_event_at)}"
            ),
            (
                "  ring         "
                f"size={ring_stats.size}/{ring_stats.capacity}  "
                f"total_pushed={ring_stats.total_pushed}  evicted={ring_stats.evicted}"
            ),
            (
                "               "
                f"persistence_queued={ring_stats.persistence_queued}  "
                f"persistence_filtered={ring_stats.persistence_filtered}"
            ),
            (
                "               "
                f"persistence_dropped={ring_stats.persistence_dropped}  "
                f"persistence_errors={ring_stats.persistence_errors}"
            ),
            (
                "               "
                f"oldest_event_at={_format_event_time(ring_stats.oldest_event_time)}  "
                f"newest_event_at={_format_event_time(ring_stats.newest_event_time)}"
            ),
            (
                "  persistence  "
                f"queue={persistence_stats.queue_size}/{persistence_stats.queue_capacity}  "
                f"submitted={persistence_stats.submitted}  "
                f"queued={persistence_stats.queued}  "
                f"filtered={persistence_stats.filtered}"
            ),
            (
                "               "
                f"dropped_queue_full={persistence_stats.dropped_queue_full}  "
                f"stopped_rejected={persistence_stats.stopped_rejected}  "
                f"batches_flushed={persistence_stats.batches_flushed}"
            ),
            (
                "               "
                f"dropped_low_disk={persistence_stats.dropped_low_disk}  "
                f"rows_inserted={persistence_stats.rows_inserted}  "
                f"failed_batches={persistence_stats.failed_batches}  "
                f"pruned_rows={persistence_stats.pruned_rows}"
            ),
            (
                "               "
                f"last_flush_at={_format_event_time(persistence_stats.last_flush_at)}  "
                f"unflushed_on_shutdown={persistence_stats.unflushed_on_shutdown}  "
                f"running={str(persistence_stats.running).lower()}"
            ),
        )
    )


async def _log_stats_loop(
    router: EventRouter,
    buffer: TelemetryRingBuffer,
    worker: HalfSyncHalfAsyncPersistenceWorker,
    interval: float,
) -> None:
    while True:
        await asyncio.sleep(interval)
        LOGGER.info(
            "%s",
            _format_stats("Runtime stats", router.stats(), await buffer.stats(), worker.stats()),
        )


_DEFAULT_SLM_CONFIG_PATH = (
    Path(__file__).resolve().parent / "slm_pipeline" / "resources" / "slm.yaml"
)


def _load_slm_config(
    config_path: str | Path | None = None,
    *,
    enable_override: bool | None = None,
) -> SlmConfig:
    """Load SlmConfig from YAML with EAA_SLM_* env and CLI overrides."""
    target = Path(config_path).expanduser() if config_path else _DEFAULT_SLM_CONFIG_PATH
    cfg = SlmConfig.from_yaml(target) if target.is_file() else SlmConfig.default()

    updates: dict[str, Any] = {}
    if enable_override is not None:
        updates["enabled"] = enable_override
    elif (raw_enabled := os.environ.get("EAA_SLM_ENABLED")) is not None and raw_enabled != "":
        updates["enabled"] = raw_enabled.strip().lower() in {"1", "true", "yes", "on"}

    if base_url := os.environ.get("EAA_SLM_BASE_URL"):
        updates["llama"] = cfg.llama.model_copy(update={"base_url": base_url.strip()})

    return cfg.model_copy(update=updates) if updates else cfg


async def run(
    settings: Settings,
    *,
    control_settings: OrchestratorSettings | None = None,
    slm_config: SlmConfig | None = None,
    duration: float = 0.0,
    stats_interval: float = 10.0,
) -> None:
    """Run the unified orchestrator pipeline until ``duration`` elapses or a signal arrives."""
    resolved_slm = slm_config if slm_config is not None else _load_slm_config()
    pipeline = ContinuousPipeline(
        settings=control_settings or OrchestratorSettings.from_env(),
        event_settings=settings,
        enable_tts=True,
        enable_hmi=True,
        slm_config=resolved_slm,
    )
    stats_task: asyncio.Task[None] | None = None
    installed_signals: list[signal.Signals] = []

    try:
        await pipeline.start()
        assert pipeline.router is not None
        assert pipeline.ring_buffer is not None

        LOGGER.info(
            "EAA orchestrator running: db=%s ipc=%s ring=%d tts=%s hmi=%s slm_enabled=%s dev_mode=%s",
            "disabled (DEV_MODE)" if settings.dev_mode else settings.db_path,
            settings.ipc_dir,
            settings.ring_capacity,
            pipeline.tts.endpoint,
            pipeline.hmi.endpoint,
            resolved_slm.enabled,
            settings.dev_mode,
        )

        stop_event = asyncio.Event()
        installed_signals = _install_signal_handlers(stop_event)
        if stats_interval > 0 and pipeline.persistence_worker is not None:
            stats_task = asyncio.create_task(
                _log_stats_loop(
                    pipeline.router,
                    pipeline.ring_buffer,
                    pipeline.persistence_worker,
                    stats_interval,
                ),
                name="eaa-stats",
            )

        if duration > 0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=duration)
            except TimeoutError:
                LOGGER.info("Run duration %.1fs elapsed; shutting down", duration)
        else:
            await stop_event.wait()
        LOGGER.info("Shutdown requested")
    finally:
        if stats_task is not None:
            stats_task.cancel()
            await asyncio.gather(stats_task, return_exceptions=True)
        router = pipeline.router
        buffer = pipeline.ring_buffer
        worker = pipeline.persistence_worker
        await pipeline.stop()
        _remove_signal_handlers(installed_signals)

        if router is not None and buffer is not None and worker is not None:
            LOGGER.info(
                "%s",
                _format_stats(
                    "Final stats",
                    router.stats(),
                    await buffer.stats(),
                    worker.stats(),
                ),
            )


def _build_settings(args: argparse.Namespace) -> Settings:
    settings = Settings.from_env()
    updates: dict[str, object] = {}
    if args.db_path:
        updates["db_path"] = Path(args.db_path).expanduser()
    if args.ipc_dir:
        updates["ipc_dir"] = Path(args.ipc_dir).expanduser()
    if args.log_level:
        updates["log_level"] = args.log_level.upper()
    if getattr(args, "persist_cv", False):
        updates["persist_event_types"] = frozenset(
            set(settings.persist_event_types) | {EventType.CV_FRAME}
        )
    return replace(settings, **updates)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eaa-orchestrator",
        description="Run the unified EAA orchestrator (EventRouter + FSM/Arbiter/MCU + SQLite + SLM + TTS + HMI).",
    )
    parser.add_argument("--db-path", help="SQLite database path")
    parser.add_argument("--ipc-dir", help="ZeroMQ IPC directory (default: /tmp/eaa)")
    parser.add_argument("--slm-config", default=None, help="Path to SLM YAML config")
    parser.add_argument(
        "--enable-slm",
        dest="enable_slm",
        action="store_true",
        default=None,
        help="Enable local SLM fallback (overrides slm.yaml and EAA_SLM_ENABLED)",
    )
    parser.add_argument(
        "--disable-slm",
        dest="enable_slm",
        action="store_false",
        help="Disable local SLM fallback",
    )
    parser.add_argument("--duration", type=float, default=0.0, help="Auto-stop after N seconds")
    parser.add_argument("--stats-interval", type=float, default=10.0, help="Stats log interval (s)")
    parser.add_argument("--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR")
    parser.add_argument(
        "--persist-cv",
        action="store_true",
        help="Also persist CV frames (default: ring-buffer only)",
    )
    return parser


def cli(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = _build_settings(args)
    slm_config = _load_slm_config(args.slm_config, enable_override=args.enable_slm)
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    try:
        asyncio.run(
            run(
                settings,
                slm_config=slm_config,
                duration=args.duration,
                stats_interval=args.stats_interval,
            )
        )
    except KeyboardInterrupt:
        return 130
    except Exception:
        LOGGER.exception("EAA orchestrator terminated with an error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli())
