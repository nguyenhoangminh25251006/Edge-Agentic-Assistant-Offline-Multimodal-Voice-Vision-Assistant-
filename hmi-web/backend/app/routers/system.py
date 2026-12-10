"""System info, health, live state snapshot and the multiplexed WebSocket stream."""

from __future__ import annotations

import time
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from .. import __version__
from ..auth_deps import UserDep, origin_allowed, websocket_user
from ..deps import Services, get_services, get_ws_services
from ..schemas import (
    CalibrationBounds,
    CloudStatus,
    DiagnosticsDefaults,
    SensorItem,
    SpeedLimits,
    StateSnapshot,
    StationInfo,
    SystemInfo,
    TelemetryThresholds,
    UpdateStatus,
    WsMessage,
)

router = APIRouter(tags=["system"])
ServicesDep = Annotated[Services, Depends(get_services)]


def _refresh_connection(services: Services) -> None:
    services.state.set_connection(database_available=services.logs.available)


@router.get("/api/health")
async def health(services: ServicesDep) -> dict[str, object]:
    conn = services.state.connection
    return {
        "status": "ok",
        "version": __version__,
        "orchestrator_connected": conn.orchestrator_connected,
        "last_message_at": conn.last_message_at,
        "database_available": services.logs.available,
        "websocket_clients": services.hub.client_count,
        "ingest": services.ingest.stats,
        "server_time": time.time(),
    }


@router.get("/api/system", response_model=SystemInfo)
async def system_info(services: ServicesDep, user: UserDep) -> SystemInfo:
    cfg = services.settings
    raw = cfg.master_config
    station = services.state.station
    stations = [StationInfo(id=sid, name=name, host=host) for sid, name, host in cfg.stations]
    sensors = [SensorItem(id=sid, label=label) for sid, label in cfg.sensors]
    cloud_cfg = raw.get("cloud") if isinstance(raw.get("cloud"), dict) else {}
    updates_cfg = raw.get("updates") if isinstance(raw.get("updates"), dict) else {}
    return SystemInfo(
        station=station,
        stations=stations or [station],
        sensors=sensors,
        operator=user.display_name,
        speed_limits=SpeedLimits(
            min_mms=cfg.speed_min_mms, max_mms=cfg.speed_max_mms, step_mms=cfg.speed_step_mms
        ),
        thresholds=TelemetryThresholds.model_validate(raw.get("thresholds") or {}),
        calibration_bounds=CalibrationBounds.model_validate(raw.get("calibration_bounds") or {}),
        diagnostics_defaults=DiagnosticsDefaults.model_validate(raw.get("diagnostics_defaults") or {}),
        cloud=CloudStatus.model_validate(cloud_cfg),
        updates=UpdateStatus(
            current_version=cfg.app_version,
            build=cfg.app_build,
            **{k: v for k, v in updates_cfg.items() if k not in {"current_version", "build"}},
        ),
    )


@router.get("/api/state", response_model=StateSnapshot)
async def state_snapshot(services: ServicesDep, _user: UserDep) -> StateSnapshot:
    _refresh_connection(services)
    return services.state.snapshot()


@router.websocket("/ws")
async def stream(websocket: WebSocket) -> None:
    services = get_ws_services(websocket)
    if not origin_allowed(websocket, services):
        await websocket.accept()
        await websocket.close(code=4403)
        return
    user, token = await websocket_user(websocket)
    if user is None:
        await websocket.accept()
        await websocket.close(code=4401)
        return
    _refresh_connection(services)
    initial = WsMessage(type="snapshot", data=services.state.snapshot().model_dump(mode="json"))

    async def guard() -> bool:
        return await services.auth.resolve_session(token, touch=False) is not None

    await services.hub.serve(websocket, initial, guard=guard if services.auth.enabled else None)


@router.websocket("/ws/telemetry")
async def diagnostics_telemetry_stream(websocket: WebSocket) -> None:
    services = get_ws_services(websocket)
    if not origin_allowed(websocket, services):
        await websocket.accept()
        await websocket.close(code=4403)
        return
    user, token = await websocket_user(websocket)
    if user is None:
        await websocket.accept()
        await websocket.close(code=4401)
        return

    simulator = websocket.app.state.diagnostics_simulator
    queue = simulator.subscribe()
    await websocket.accept()
    last_auth_check = time.monotonic()
    try:
        while True:
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=0.05)
            except TimeoutError:
                pass
            except WebSocketDisconnect:
                return

            try:
                frame = queue.get_nowait()
            except asyncio.QueueEmpty:
                continue
            try:
                await websocket.send_json(frame)
            except WebSocketDisconnect:
                return

            if time.monotonic() - last_auth_check >= 30.0:
                if services.auth.enabled and await services.auth.resolve_session(token, touch=False) is None:
                    await websocket.close(code=4401)
                    return
                last_auth_check = time.monotonic()
    finally:
        simulator.unsubscribe(queue)


@router.websocket("/ws/audio")
async def audio_ingest_stream(websocket: WebSocket) -> None:
    """Receive 16 kHz mono Int16 PCM chunks from the browser mic and forward to STT."""
    import os
    import tempfile
    import zmq

    services = get_ws_services(websocket)
    if not origin_allowed(websocket, services):
        await websocket.accept()
        await websocket.close(code=4403)
        return
    user, _token = await websocket_user(websocket)
    if user is None:
        await websocket.accept()
        await websocket.close(code=4401)
        return

    endpoint = os.getenv("EAA_STT_AUDIO_ENDPOINT")
    if not endpoint:
        if os.name == "nt":
            endpoint = "tcp://127.0.0.1:5575"
        else:
            ipc_dir = os.getenv("EAA_IPC_DIR") or os.path.join(tempfile.gettempdir(), "eaa")
            endpoint = f"ipc://{os.path.join(ipc_dir, 'stt_audio.pull')}"

    ctx = zmq.Context.instance()
    sock = ctx.socket(zmq.PUSH)
    sock.setsockopt(zmq.LINGER, 0)
    sock.setsockopt(zmq.SNDHWM, 200)
    sock.connect(endpoint)

    await websocket.accept()
    try:
        while True:
            pcm_bytes = await websocket.receive_bytes()
            if pcm_bytes:
                try:
                    sock.send(pcm_bytes, flags=zmq.NOBLOCK)
                except zmq.Again:
                    pass
    except WebSocketDisconnect:
        return
    finally:
        sock.close(linger=0)
