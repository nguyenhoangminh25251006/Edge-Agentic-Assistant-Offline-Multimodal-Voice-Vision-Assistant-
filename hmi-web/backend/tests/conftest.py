"""Shared fixtures for HMI auth tests (temp DB, no ZeroMQ)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from app.auth_store import AuthStore
from app.commands import CommandPublisher
from app.config import Settings
from app.ingest import OrchestratorIngest
from app.main import create_app

PASSWORD = "correct-horse"


async def _async_noop(*_args: object, **_kwargs: object) -> None:
    return None


def _sync_noop(*_args: object, **_kwargs: object) -> None:
    return None


def _seed_user(
    path: Path,
    username: str,
    display_name: str,
    password: str,
    *,
    disabled: bool = False,
) -> None:
    async def run() -> None:
        store = AuthStore(path, iterations=1000)
        await store.connect()
        try:
            await store.create_user(username, display_name, password, disabled=disabled)
        finally:
            await store.close()

    asyncio.run(run())


@pytest.fixture
def make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Factory returning a TestClient with a clean auth DB and no ZMQ sockets."""

    def _make(
        *,
        bootstrap: bool = True,
        enabled: bool = True,
        users: tuple[tuple[str, str, str, bool], ...] = (),
    ) -> TestClient:
        suffix = uuid4().hex[:12]
        db = tmp_path / f"auth-{suffix}.db"
        monkeypatch.setenv("EAA_HMI_AUTH_ENABLED", "true" if enabled else "false")
        monkeypatch.setenv("EAA_HMI_AUTH_DB", str(db))
        monkeypatch.setenv("EAA_HMI_PBKDF2_ITERATIONS", "1000")
        monkeypatch.setenv("EAA_HMI_SESSION_TTL_S", "86400")
        monkeypatch.setenv("EAA_HMI_COOKIE_SECURE", "false")
        monkeypatch.setenv("EAA_IPC_DIR", str(tmp_path / f"ipc-{suffix}"))
        monkeypatch.setenv("EAA_HMI_FRONTEND_DIST", str(tmp_path / f"dist-{suffix}"))
        monkeypatch.delenv("EAA_DB_PATH", raising=False)
        if bootstrap:
            monkeypatch.setenv("EAA_HMI_BOOTSTRAP_USER", "alice")
            monkeypatch.setenv("EAA_HMI_BOOTSTRAP_PASSWORD", PASSWORD)
            monkeypatch.setenv("EAA_HMI_BOOTSTRAP_NAME", "Alice")
        else:
            monkeypatch.delenv("EAA_HMI_BOOTSTRAP_USER", raising=False)
            monkeypatch.delenv("EAA_HMI_BOOTSTRAP_PASSWORD", raising=False)
            monkeypatch.delenv("EAA_HMI_BOOTSTRAP_NAME", raising=False)
        for username, display_name, password, disabled in users:
            _seed_user(db, username, display_name, password, disabled=disabled)

        monkeypatch.setattr(OrchestratorIngest, "start", _async_noop)
        monkeypatch.setattr(OrchestratorIngest, "stop", _async_noop)
        monkeypatch.setattr(CommandPublisher, "start", _sync_noop)
        monkeypatch.setattr(CommandPublisher, "stop", _sync_noop)
        app = create_app(Settings.from_env())
        return TestClient(app)

    return _make


@pytest.fixture
def logged_in(make_client) -> Iterator[TestClient]:
    with make_client() as client:
        response = client.post(
            "/api/auth/login",
            json={"username": "alice", "password": PASSWORD},
        )
        assert response.status_code == 200, response.text
        yield client
