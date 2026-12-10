"""cv_coordinator.py — Orchestrator-side CV protocol, token authority & replay client.

Implements the orchestrator responsibilities from the compiled v6.2 + P1 spec:
- cv.rpc REQ client (HELLO, ARM, DISARM, START, STOP, STATUS, ACK_STOP, REPLAY)
- cv.pub SUB ingestion (cv.stop_request, cv.inspection, cv.health)
- Local monotonic receipt clock freshness & 10 s inspection token dwell
- Durable SQLite persistence BEFORE ACK_STOP and BEFORE RESUME
- Single PAUSE dispatch + idempotent duplicate ACK_STOP
- Sequence-gap REPLAY (strictly non-actuating audit/repair)
- hold_on_* / CH-129 disposition & active-token arbiter gating
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import zmq
import zmq.asyncio

from constants.zmq_topics import (
    TOPIC_CV_HEALTH,
    TOPIC_CV_INSPECTION,
    TOPIC_CV_STOP_REQUEST,
    CvEndpoints,
)
from db_client.cv_store import CvInspectionStore
from safety.arbiter import SafetyInvariantArbiter
from schemas.fsm import SystemState

LOGGER = logging.getLogger("eaa.cv_coordinator")

MIN_SPEED_MMS = 12.0
MAX_SPEED_MMS = 60.0


@dataclass(frozen=True, slots=True)
class CvCoordinatorConfig:
    max_dwell_s: float = 10.0
    verdict_max_age_ms: float = 5000.0
    hold_on_fail: bool = False
    hold_on_fail_review: bool = False
    hold_on_board_not_aligned: bool = False
    rpc_timeout_ms: int = 1000


@dataclass(slots=True)
class ActiveInspectionToken:
    inspection_id: str
    session_id: str
    stop_event_id: str
    stop_seq: int
    activated_mono: float
    deadline_mono: float


class CvRpcClient:
    """Async ZMQ REQ client for ``cv.rpc``."""

    def __init__(self, endpoint: str, *, timeout_ms: int = 1000) -> None:
        self._endpoint = endpoint
        self._timeout_ms = timeout_ms
        self._ctx = zmq.asyncio.Context.instance()
        self._sock: zmq.asyncio.Socket | None = None

    def _ensure_socket(self) -> zmq.asyncio.Socket:
        if self._sock is None:
            sock = self._ctx.socket(zmq.REQ)
            sock.setsockopt(zmq.LINGER, 0)
            sock.setsockopt(zmq.RCVTIMEO, self._timeout_ms)
            sock.setsockopt(zmq.SNDTIMEO, self._timeout_ms)
            sock.connect(self._endpoint)
            self._sock = sock
        return self._sock

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close(linger=0)
            self._sock = None

    async def call(self, cmd: str, **params: Any) -> dict[str, Any]:
        sock = self._ensure_socket()
        req = {"cmd": cmd, "req_id": uuid.uuid4().hex, **params}
        try:
            await sock.send(json.dumps(req, separators=(",", ":")).encode("utf-8"))
            raw = await sock.recv()
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {"ok": False, "error": "INTERNAL"}
        except Exception as exc:
            # Reset REQ socket on timeout/state desync
            self.close()
            LOGGER.warning("cv.rpc %s failed: %s", cmd, exc)
            return {"ok": False, "error": "INTERNAL", "detail": str(exc)}


class CvCoordinator:
    """Coordinates CV session, inspection tokens, persistence, and FSM/arbiter actions."""

    def __init__(
        self,
        *,
        store: CvInspectionStore,
        arbiter: SafetyInvariantArbiter,
        rpc_client: CvRpcClient | None = None,
        endpoints: CvEndpoints | None = None,
        config: CvCoordinatorConfig | None = None,
        get_fsm_state: Callable[[], SystemState],
        dispatch_pause: Callable[[str, str], Awaitable[bool]],
        dispatch_resume: Callable[[str, str, str], Awaitable[bool]],
        publish_hmi: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_operational_fault: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._arbiter = arbiter
        self._cfg = config or CvCoordinatorConfig()
        self._endpoints = endpoints or CvEndpoints.default()
        self._rpc = rpc_client or CvRpcClient(
            self._endpoints.cv_rpc, timeout_ms=self._cfg.rpc_timeout_ms
        )
        self._get_fsm_state = get_fsm_state
        self._dispatch_pause = dispatch_pause
        self._dispatch_resume = dispatch_resume
        self._publish_hmi = publish_hmi
        self._on_fault = on_operational_fault

        self.session_id: str | None = None
        self.inspection_enabled: bool = True
        self.belt_speed_mms: float = 13.0
        self.last_seq: int = 0
        self.active_token: ActiveInspectionToken | None = None
        self.operational_faults: list[str] = []

    # ------------------------------------------------------------------
    # Session & Speed Control
    # ------------------------------------------------------------------

    async def hello(self, session_id: str | None = None) -> dict[str, Any]:
        sid = session_id or uuid.uuid4().hex
        res = await self._rpc.call("HELLO", session_id=sid)
        if res.get("ok"):
            self.invalidate_token("session_change")
            self.session_id = str(res["session_id"])
            self.last_seq = 0
        return res

    async def activate(self, *, renew_session: bool = False) -> dict[str, Any]:
        if renew_session or not self.session_id:
            hello = await self.hello(self.session_id)
            if not hello.get("ok"):
                return hello

        armed = await self.arm(self.belt_speed_mms)
        if armed.get("error") == "BAD_STATE":
            hello = await self.hello(self.session_id)
            if not hello.get("ok"):
                return hello
            armed = await self.arm(self.belt_speed_mms)
        if not armed.get("ok"):
            return armed
        return await self.start(self.belt_speed_mms)

    async def deactivate(self, *, disarm: bool = False) -> dict[str, Any]:
        if not self.session_id:
            return {"ok": True, "skipped": True}

        stopped = await self.stop()
        if not disarm:
            return stopped

        disarmed = await self.disarm()
        if stopped.get("ok") and disarmed.get("ok"):
            return {"ok": True}
        return {
            "ok": False,
            "error": "LIFECYCLE_FAILED",
            "stop": stopped,
            "disarm": disarmed,
        }

    async def arm(self, belt_speed_mms: float) -> dict[str, Any]:
        if not (MIN_SPEED_MMS <= belt_speed_mms <= MAX_SPEED_MMS):
            raise ValueError(
                f"belt_speed_mms={belt_speed_mms} outside [{MIN_SPEED_MMS}, {MAX_SPEED_MMS}]"
            )
        res = await self._rpc.call("ARM", belt_speed_mms=float(belt_speed_mms))
        if res.get("ok"):
            self.belt_speed_mms = float(belt_speed_mms)
        return res

    async def disarm(self) -> dict[str, Any]:
        self.invalidate_token("disarm")
        return await self._rpc.call("DISARM")

    async def start(self, belt_speed_mms: float | None = None) -> dict[str, Any]:
        if belt_speed_mms is not None:
            if not (MIN_SPEED_MMS <= belt_speed_mms <= MAX_SPEED_MMS):
                raise ValueError(
                    f"belt_speed_mms={belt_speed_mms} outside [{MIN_SPEED_MMS}, {MAX_SPEED_MMS}]"
                )
            self.belt_speed_mms = float(belt_speed_mms)
            return await self._rpc.call("START", belt_speed_mms=self.belt_speed_mms)
        return await self._rpc.call("START")

    async def stop(self) -> dict[str, Any]:
        self.invalidate_token("stop")
        return await self._rpc.call("STOP")

    def invalidate_token(self, reason: str) -> None:
        if self.active_token is not None:
            LOGGER.info(
                "Invalidating inspection token %s (reason=%s)",
                self.active_token.inspection_id,
                reason,
            )
            self.active_token = None
        self._arbiter.clear_inspection_token()

    def check_token_dwell(self, now_mono: float | None = None) -> bool:
        """Expire active token if dwell > max_dwell_s (10 s) on orchestrator monotonic clock."""
        if self.active_token is None:
            return False
        now = time.monotonic() if now_mono is None else now_mono
        if now > self.active_token.deadline_mono:
            self.invalidate_token("dwell_timeout")
            return False
        return True

    # ------------------------------------------------------------------
    # Inbound cv.pub Handling
    # ------------------------------------------------------------------

    async def handle_cv_message(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        received_mono: float | None = None,
    ) -> None:
        now_mono = time.monotonic() if received_mono is None else received_mono
        self.check_token_dwell(now_mono)

        if topic == TOPIC_CV_HEALTH:
            await self._handle_health(payload)
            return

        seq = payload.get("seq")
        sid = payload.get("session_id")
        if isinstance(seq, int) and sid == self.session_id and not payload.get("replayed", False):
            if seq > self.last_seq + 1:
                await self._trigger_replay(self.last_seq + 1)
            if seq > self.last_seq:
                self.last_seq = seq

        if topic == TOPIC_CV_STOP_REQUEST:
            await self._handle_stop_request(payload, now_mono)
        elif topic == TOPIC_CV_INSPECTION:
            await self._handle_inspection(payload, now_mono)

    async def _handle_health(self, payload: dict[str, Any]) -> None:
        sid = payload.get("session_id")
        remote_last_seq = payload.get("last_seq")
        if (
            self.session_id
            and sid == self.session_id
            and isinstance(remote_last_seq, int)
            and remote_last_seq > self.last_seq
        ):
            await self._trigger_replay(self.last_seq + 1)
            self.last_seq = remote_last_seq

    async def _trigger_replay(self, from_seq: int) -> None:
        if not self.session_id:
            return
        res = await self._rpc.call("REPLAY", session_id=self.session_id, from_seq=from_seq)
        if not res.get("ok"):
            await self._record_fault(f"replay_failed:{res.get('error')}")
            return
        if res.get("truncated"):
            await self._record_fault(
                f"replay_truncated:from={from_seq}:oldest={res.get('oldest_seq')}"
            )
        # Normative §4.2: Replayed events are strictly audit/repair; NEVER trigger PAUSE/RESUME.
        for ev in res.get("events", []):
            ev_seq = ev.get("seq")
            if isinstance(ev_seq, int) and ev_seq > self.last_seq:
                self.last_seq = ev_seq
            if ev.get("kind") == TOPIC_CV_STOP_REQUEST:
                await self._record_fault(
                    f"unresolved_stop_delivery_via_replay:seq={ev_seq}:event_id={ev.get('event_id')}"
                )

    async def _handle_stop_request(self, payload: dict[str, Any], now_mono: float) -> None:
        # §3.3 Step 1: Admission Gate
        if payload.get("replayed", False):
            return
        if not self.inspection_enabled:
            return
        if self._get_fsm_state() != SystemState.RUNNING:
            # Allow idempotent ACK if we already bound this exact active token & transitioned
            if (
                self.active_token is not None
                and payload.get("inspection_id") == self.active_token.inspection_id
                and payload.get("event_id") == self.active_token.stop_event_id
                and payload.get("session_id") == self.session_id
            ):
                await self._send_ack_stop(payload)
            return
        if payload.get("session_id") != self.session_id:
            return

        event_id = str(payload.get("event_id") or "")
        inspection_id = str(payload.get("inspection_id") or "")
        seq = payload.get("seq")
        if not event_id or not inspection_id or not isinstance(seq, int):
            return

        # Idempotent duplicate check
        if (
            self.active_token is not None
            and self.active_token.inspection_id == inspection_id
            and self.active_token.stop_event_id == event_id
        ):
            await self._send_ack_stop(payload)
            return

        # §3.3 Step 2: Atomic Token Binding & Durable Persistence BEFORE ACK_STOP
        deadline = now_mono + self._cfg.max_dwell_s
        try:
            await self._store.persist_stop_request(
                inspection_id=inspection_id,
                session_id=self.session_id,
                event_id=event_id,
                seq=seq,
                payload=payload,
            )
        except Exception as exc:
            await self._record_fault(f"stop_persist_failed:{exc}")
            return

        # §3.3 Step 3: Single Transition & PAUSE Dispatch
        async def _apply_pause() -> bool:
            return await self._dispatch_pause(event_id, inspection_id)

        try:
            dispatched = await self._store.commit_fsm_transition_and_dedup(
                event_id=event_id,
                inspection_id=inspection_id,
                action="PAUSE",
                apply_fsm=_apply_pause,
            )
        except Exception as exc:
            await self._record_fault(f"stop_pause_failed:{exc}")
            return

        if not dispatched:
            return

        self.active_token = ActiveInspectionToken(
            inspection_id=inspection_id,
            session_id=self.session_id,
            stop_event_id=event_id,
            stop_seq=seq,
            activated_mono=now_mono,
            deadline_mono=deadline,
        )
        self._arbiter.set_inspection_token(
            inspection_id,
            session_id=self.session_id,
            deadline_mono=deadline,
        )

        # §3.3 Step 4: Post-Commit ACK_STOP Emission
        await self._send_ack_stop(payload)

    async def _send_ack_stop(self, payload: dict[str, Any]) -> None:
        await self._rpc.call(
            "ACK_STOP",
            event_id=payload["event_id"],
            inspection_id=payload["inspection_id"],
            session_id=payload["session_id"],
            seq=payload["seq"],
        )

    async def _handle_inspection(self, payload: dict[str, Any], received_mono: float) -> None:
        # §4.1 & §6.1: Validate live verdict, session, active token, dwell, and local monotonic age
        if payload.get("replayed", False):
            return
        if not self.session_id or payload.get("session_id") != self.session_id:
            return
        tok = self.active_token
        if tok is None:
            return
        if payload.get("inspection_id") != tok.inspection_id:
            return
        if received_mono > tok.deadline_mono:
            self.invalidate_token("dwell_timeout")
            return

        verdict_age_ms = (time.monotonic() - received_mono) * 1000.0
        if verdict_age_ms > self._cfg.verdict_max_age_ms:
            self.invalidate_token("stale_verdict")
            return

        event_id = str(payload.get("event_id") or "")
        verdict = str(payload.get("verdict") or "")
        reason = payload.get("reason")
        seq = payload.get("seq")
        if not event_id or not verdict or not isinstance(seq, int):
            return

        # §6.1 Pre-Resume Durability: persist in SQLite WAL BEFORE HMI & BEFORE RESUME
        try:
            await self._store.persist_verdict(
                inspection_id=tok.inspection_id,
                session_id=self.session_id,
                event_id=event_id,
                seq=seq,
                verdict=verdict,
                reason=str(reason) if reason is not None else None,
                payload=payload,
            )
        except Exception as exc:
            self.invalidate_token("verdict_persist_failed")
            await self._record_fault(f"verdict_persist_failed:{exc}")
            return

        # Best-effort HMI publish
        if self._publish_hmi is not None:
            try:
                await self._publish_hmi(payload)
                await self._store.mark_hmi_sent(tok.inspection_id)
            except Exception as exc:
                LOGGER.warning("HMI publish failed for inspection %s: %s", tok.inspection_id, exc)

        # Disposition matrix (§6.1)
        hold = (
            (verdict == "FAIL" and self._cfg.hold_on_fail)
            or (verdict == "FAIL_REVIEW" and self._cfg.hold_on_fail_review)
            or (verdict == "BOARD_NOT_ALIGNED" and self._cfg.hold_on_board_not_aligned)
        )
        if hold:
            # Remain PAUSED requiring CH-129 operator restart; close token
            self.invalidate_token(f"hold_on_{verdict.lower()}")
            stopped = await self.stop()
            if not stopped.get("ok"):
                LOGGER.error("Failed to stop CV after held verdict: %s", stopped)
            return

        async def _apply_resume() -> bool:
            return await self._dispatch_resume(event_id, tok.inspection_id, self.session_id or "")

        try:
            await self._store.commit_fsm_transition_and_dedup(
                event_id=event_id,
                inspection_id=tok.inspection_id,
                action="RESUME",
                apply_fsm=_apply_resume,
            )
        finally:
            self.invalidate_token("inspection_completed")

    async def retry_unsent_hmi(self, *, limit: int = 50) -> int:
        """Republish persisted verdicts whose ``hmi_sent = 0`` (outbox retry)."""
        if self._publish_hmi is None:
            return 0
        sent = 0
        for inspection_id, payload in await self._store.list_unsent_hmi(limit=limit):
            try:
                await self._publish_hmi(payload)
                await self._store.mark_hmi_sent(inspection_id)
                sent += 1
            except Exception as exc:
                LOGGER.warning("HMI outbox retry failed for %s: %s", inspection_id, exc)
        return sent

    async def _record_fault(self, msg: str) -> None:
        self.operational_faults.append(msg)
        LOGGER.error("CV operational fault: %s", msg)
        if self._on_fault is not None:
            await self._on_fault(msg)
