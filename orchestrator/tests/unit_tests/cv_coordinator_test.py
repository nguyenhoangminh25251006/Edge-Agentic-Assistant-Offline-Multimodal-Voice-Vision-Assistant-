"""Acceptance tests for CvCoordinator, CvInspectionStore & SafetyInvariantArbiter CV token (T21/T29/T30/T39/T41/T42)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from cv_coordinator import CvCoordinator, CvCoordinatorConfig
from db_client.cv_store import CvInspectionStore
from db_client.database import Database
from safety.arbiter import SafetyInvariantArbiter
from schemas.arbiter import SensorReading
from schemas.fsm import Action, SystemState


class _NominalSensor:
    async def latest(self) -> SensorReading:
        return SensorReading(
            estop_closed=True,
            pe_clear=True,
            motor_current_ma=500.0,
            infrared_temp_celsius=30.0,
            motor_enabled=True,
            sensors_ok=True,
            conveyor_speed_mms=13.0,
            sensor_timestamp_ms=100,
            last_frame_age_ms=10.0,
            link_state="UP",
            hb_valid=True,
            fault_latched=False,
        )


class _FakeRpc:
    def __init__(self, replay_events: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._replay_events = replay_events or []
        self.bad_state_once = False

    async def call(self, cmd: str, **params: Any) -> dict[str, Any]:
        self.calls.append((cmd, params))
        if cmd == "ARM" and self.bad_state_once:
            self.bad_state_once = False
            return {"ok": False, "error": "BAD_STATE"}
        if cmd == "HELLO":
            return {"ok": True, "session_id": params.get("session_id", "s1")}
        if cmd == "REPLAY":
            return {
                "ok": True,
                "session_id": params.get("session_id"),
                "oldest_seq": 1,
                "newest_seq": 5,
                "truncated": False,
                "events": self._replay_events,
            }
        return {"ok": True}


async def _make_coordinator(
    tmp_path: Path,
    *,
    config: CvCoordinatorConfig | None = None,
    replay_events: list[dict[str, Any]] | None = None,
):
    db = Database(tmp_path / "test_cv.db")
    await db.connect()
    store = CvInspectionStore(db)
    arbiter = SafetyInvariantArbiter(_NominalSensor())
    rpc = _FakeRpc(replay_events=replay_events)

    state = {"fsm": SystemState.RUNNING, "pauses": 0, "resumes": 0}

    async def _pause(event_id: str, inspection_id: str) -> bool:
        state["pauses"] += 1
        state["fsm"] = SystemState.PAUSED
        return True

    async def _resume(event_id: str, inspection_id: str, session_id: str) -> bool:
        dec = await arbiter.evaluate(
            Action.RESUME,
            origin="cv",
            payload={
                "event_id": event_id,
                "inspection_id": inspection_id,
                "session_id": session_id,
                "inspecting": state["fsm"] == SystemState.PAUSED,
                "replayed": False,
            },
        )
        if not dec.permitted:
            return False
        state["resumes"] += 1
        state["fsm"] = SystemState.RUNNING
        return True

    coord = CvCoordinator(
        store=store,
        arbiter=arbiter,
        rpc_client=rpc,  # type: ignore[arg-type]
        config=config or CvCoordinatorConfig(),
        get_fsm_state=lambda: state["fsm"],
        dispatch_pause=_pause,
        dispatch_resume=_resume,
    )
    await coord.hello("s1")
    return db, store, arbiter, rpc, coord, state


@pytest.mark.asyncio
async def test_cv_lifecycle_activate_and_deactivate(tmp_path: Path) -> None:
    db, _, _, rpc, coord, _ = await _make_coordinator(tmp_path)
    try:
        rpc.bad_state_once = True
        started = await coord.activate()
        assert started["ok"] is True
        assert [cmd for cmd, _ in rpc.calls] == [
            "HELLO",
            "ARM",
            "HELLO",
            "ARM",
            "START",
        ]

        stopped = await coord.deactivate(disarm=True)
        assert stopped["ok"] is True
        assert [cmd for cmd, _ in rpc.calls[-2:]] == ["STOP", "DISARM"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_cv_monitor_arms_without_starting_inspection(tmp_path: Path) -> None:
    db, _, _, rpc, coord, _ = await _make_coordinator(tmp_path)
    try:
        result = await coord.monitor()

        assert result["ok"] is True
        assert rpc.calls[-1] == ("ARM", {"belt_speed_mms": 13.0})
        assert not any(cmd == "START" for cmd, _ in rpc.calls)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_stop_request_outside_running_is_acked_without_actuation(tmp_path: Path) -> None:
    db, _, _, rpc, coord, state = await _make_coordinator(tmp_path)
    try:
        state["fsm"] = SystemState.IDLE
        await coord.handle_cv_message(
            "cv.stop_request",
            {
                "event_id": "ev_idle",
                "inspection_id": "insp_idle",
                "session_id": "s1",
                "seq": 1,
                "replayed": False,
            },
        )

        assert state["pauses"] == 0
        assert rpc.calls[-1][0] == "ACK_STOP"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_t29_t39_single_pause_idempotent_ack_and_resume(tmp_path: Path) -> None:
    db, store, _, rpc, coord, state = await _make_coordinator(tmp_path)
    try:
        stop_msg = {
            "kind": "cv.stop_request",
            "event_id": "ev_stop_1",
            "inspection_id": "insp_1",
            "session_id": "s1",
            "seq": 1,
            "replayed": False,
        }
        # First stop_request -> 1 PAUSE + 1 ACK_STOP
        await coord.handle_cv_message("cv.stop_request", stop_msg)
        assert state["pauses"] == 1
        assert state["fsm"] == SystemState.PAUSED
        assert any(cmd == "ACK_STOP" for cmd, _ in rpc.calls)

        # Duplicate live stop_request -> idempotent ACK_STOP, NO second PAUSE
        await coord.handle_cv_message("cv.stop_request", stop_msg)
        assert state["pauses"] == 1
        assert sum(1 for cmd, _ in rpc.calls if cmd == "ACK_STOP") == 2

        # Live PASS verdict -> persisted & RESUMEs belt, closes token
        verdict_msg = {
            "kind": "cv.inspection",
            "event_id": "ev_verdict_1",
            "inspection_id": "insp_1",
            "session_id": "s1",
            "seq": 2,
            "replayed": False,
            "verdict": "PASS",
        }
        await coord.handle_cv_message("cv.inspection", verdict_msg)
        assert state["resumes"] == 1
        assert state["fsm"] == SystemState.RUNNING
        assert coord.active_token is None

        row = await store.get_inspection("insp_1")
        assert row is not None
        assert row["verdict"] == "PASS"
        assert row["fsm_sent"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_t30_t41_token_security_and_restart_invalidation(tmp_path: Path) -> None:
    db, _, arbiter, _, coord, state = await _make_coordinator(
        tmp_path,
        config=CvCoordinatorConfig(max_dwell_s=0.05),
    )
    try:
        await coord.handle_cv_message(
            "cv.stop_request",
            {
                "event_id": "ev_s1",
                "inspection_id": "insp_1",
                "session_id": "s1",
                "seq": 1,
                "replayed": False,
            },
        )
        assert state["fsm"] == SystemState.PAUSED

        # Wrong token, wrong session, replayed event -> NEVER resume
        for bad in (
            {"event_id": "e2", "inspection_id": "wrong", "session_id": "s1", "seq": 2, "replayed": False, "verdict": "PASS"},
            {"event_id": "e3", "inspection_id": "insp_1", "session_id": "wrong", "seq": 2, "replayed": False, "verdict": "PASS"},
            {"event_id": "e4", "inspection_id": "insp_1", "session_id": "s1", "seq": 2, "replayed": True, "verdict": "PASS"},
        ):
            await coord.handle_cv_message("cv.inspection", bad)
            assert state["resumes"] == 0

        # Direct arbiter call without active token or with expired dwell -> denied
        time.sleep(0.06)
        await coord.handle_cv_message(
            "cv.inspection",
            {"event_id": "e5", "inspection_id": "insp_1", "session_id": "s1", "seq": 2, "replayed": False, "verdict": "PASS"},
        )
        assert state["resumes"] == 0
        assert coord.active_token is None
        assert arbiter._inspection_token is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_t42_sqlite_failure_blocks_ack_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, store, _, rpc, coord, state = await _make_coordinator(tmp_path)
    try:
        async def _boom(**kwargs):
            raise RuntimeError("disk I/O error")

        monkeypatch.setattr(store, "persist_stop_request", _boom)
        await coord.handle_cv_message(
            "cv.stop_request",
            {"event_id": "e1", "inspection_id": "insp_1", "session_id": "s1", "seq": 1, "replayed": False},
        )
        assert state["pauses"] == 0
        assert not any(cmd == "ACK_STOP" for cmd, _ in rpc.calls)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_t21_replay_never_actuates(tmp_path: Path) -> None:
    db, _, _, rpc, coord, state = await _make_coordinator(
        tmp_path,
        replay_events=[
            {"kind": "cv.stop_request", "event_id": "missed_1", "inspection_id": "i1", "session_id": "s1", "seq": 1, "replayed": True}
        ],
    )
    try:
        # Jump straight to seq=2 -> triggers REPLAY(from_seq=1)
        await coord.handle_cv_message(
            "cv.inspection",
            {"event_id": "e2", "inspection_id": "i1", "session_id": "s1", "seq": 2, "replayed": False, "verdict": "PASS"},
        )
        assert any(cmd == "REPLAY" for cmd, _ in rpc.calls)
        assert state["pauses"] == 0
        assert state["resumes"] == 0
        assert any("unresolved_stop_delivery_via_replay" in f for f in coord.operational_faults)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_hmi_outbox_retry_recovers_after_transient_failure(tmp_path: Path) -> None:
    db = Database(tmp_path / "test_hmi_retry.db")
    await db.connect()
    try:
        store = CvInspectionStore(db)
        arbiter = SafetyInvariantArbiter(_NominalSensor())
        rpc = _FakeRpc()
        delivered: list[dict[str, Any]] = []
        fail_first = {"flag": True}

        async def _pub(payload: dict[str, Any]) -> None:
            if fail_first["flag"]:
                raise RuntimeError("hmi temporarily down")
            delivered.append(payload)

        state = {"fsm": SystemState.RUNNING}

        async def _pause(event_id: str, inspection_id: str) -> bool:
            state["fsm"] = SystemState.PAUSED
            return True

        async def _resume(event_id: str, inspection_id: str, session_id: str) -> bool:
            state["fsm"] = SystemState.RUNNING
            return True

        coord = CvCoordinator(
            store=store,
            arbiter=arbiter,
            rpc_client=rpc,  # type: ignore[arg-type]
            get_fsm_state=lambda: state["fsm"],
            dispatch_pause=_pause,
            dispatch_resume=_resume,
            publish_hmi=_pub,
        )
        await coord.hello("s1")
        await coord.handle_cv_message(
            "cv.stop_request",
            {"event_id": "e1", "inspection_id": "i1", "session_id": "s1", "seq": 1, "replayed": False},
        )
        await coord.handle_cv_message(
            "cv.inspection",
            {"event_id": "e2", "inspection_id": "i1", "session_id": "s1", "seq": 2, "replayed": False, "verdict": "PASS"},
        )
        row = await store.get_inspection("i1")
        assert row is not None
        assert row["hmi_sent"] == 0
        assert row["fsm_sent"] == 1  # HMI failure did not block FSM

        fail_first["flag"] = False
        retried = await coord.retry_unsent_hmi()
        assert retried == 1
        assert len(delivered) == 1
        row_after = await store.get_inspection("i1")
        assert row_after is not None and row_after["hmi_sent"] == 1
    finally:
        await db.close()
