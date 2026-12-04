"""FastAPI application factory for the EAA HMI gateway (container-web)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import zmq.asyncio
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import AuthService
from .commands import CommandPublisher
from .config import Settings
from .deps import Services
from .diagnostics_simulator import DiagnosticsSimulator
from .hub import WebSocketHub
from .ingest import OrchestratorIngest
from .logs import LogQuery, LogService
from .routers import auth, camera, control, events, settings, system
from .schemas import HmiEvent, HmiSettings
from .state import HmiState

LOGGER = logging.getLogger("eaa.hmi")


def create_app(cfg: Settings | None = None) -> FastAPI:
    cfg = cfg or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        context = zmq.asyncio.Context()
        hub = WebSocketHub(cfg.ws_queue_size)
        state = HmiState(cfg, hub)
        auth_service = await AuthService.create(cfg)
        await auth_service.bootstrap_from_env()
        diagnostics_simulator = DiagnosticsSimulator()
        await diagnostics_simulator.start()
        if cfg.auth_enabled and await auth_service.count_users() == 0:
            LOGGER.error(
                "AUTH ENABLED BUT NO ACCOUNTS EXIST: provision one with "
                "`python -m app.auth_cli add-user` or set EAA_HMI_BOOTSTRAP_USER/PASSWORD. "
                "The login endpoint will return 503 until an account exists."
            )
        cal_cfg = cfg.master_config.get("calibration") if isinstance(cfg.master_config.get("calibration"), dict) else {}
        state.hmi_settings = HmiSettings.model_validate(cal_cfg)
        services = Services(
            settings=cfg,
            hub=hub,
            state=state,
            ingest=OrchestratorIngest(cfg, state, context),
            commands=CommandPublisher(cfg, context),
            logs=LogService(cfg.db_path, state),
            auth=auth_service,
        )
        services.commands.start()
        await services.ingest.start()
        state.set_connection(database_available=services.logs.available)
        if services.logs.available:
            try:
                recent = await services.logs.page(LogQuery(page=1, page_size=50))
                for entry in reversed(recent.items):
                    state.events.append(
                        HmiEvent(
                            event_id=entry.id,
                            ts=entry.ts,
                            severity=entry.severity,
                            source=entry.source,
                            description=entry.description,
                            station_id=entry.station_id,
                            pcb_id=entry.pcb_id,
                            telemetry=entry.telemetry,
                            payload=entry.payload,
                        )
                    )
            except Exception as exc:
                LOGGER.warning("Failed to seed recent events from DB: %s", exc)
        app.state.services = services
        app.state.diagnostics_simulator = diagnostics_simulator
        LOGGER.info(
            "HMI gateway ready (station=%s, db=%s, auth=%s, sub=%s, push=%s)",
            cfg.station_id,
            cfg.db_path or "memory-only",
            "enabled" if auth_service.enabled else "DISABLED",
            cfg.hmi_sub_endpoint,
            cfg.ui_push_endpoint,
        )
        try:
            yield
        finally:
            await diagnostics_simulator.stop()
            await services.ingest.stop()
            services.commands.stop()
            await services.logs.close()
            await services.auth.close()
            await hub.close()
            context.term()

    app = FastAPI(
        title="EAA HMI Gateway",
        version=__version__,
        description="Offline local Web HMI gateway for the Edge Agentic Assistant (container-web).",
        lifespan=lifespan,
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.cors_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT"],
            allow_headers=["*"],
        )

    for module in (auth, system, control, events, camera, settings):
        app.include_router(module.router)

    _mount_frontend(app, cfg.frontend_dist)
    return app


def _mount_frontend(app: FastAPI, dist: Path) -> None:
    """Serve the built React SPA (``frontend/dist``) with client-side routing fallback."""
    index = dist / "index.html"
    if not index.is_file():
        LOGGER.warning("Frontend build not found at %s; serving API only", dist)
        return
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> FileResponse:
        if path.startswith(("api/", "ws")):
            raise HTTPException(status_code=404)
        candidate = (dist / path).resolve()
        if path and candidate.is_file() and dist.resolve() in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(index)


app = create_app()
