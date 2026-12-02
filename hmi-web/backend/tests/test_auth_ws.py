"""WebSocket authentication tests."""

from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PASSWORD
from app.diagnostics_simulator import ACTIVE_PROFILE


def test_websocket_requires_login(make_client) -> None:
    with make_client() as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws") as websocket:
                websocket.receive_json()
        assert exc_info.value.code == 4401


def test_websocket_accepts_logged_in_receiving_snapshot(make_client) -> None:
    with make_client() as client:
        assert (
            client.post(
                "/api/auth/login", json={"username": "alice", "password": PASSWORD}
            ).status_code
            == 200
        )
        with client.websocket_connect("/ws") as websocket:
            message = websocket.receive_json()
            assert message["type"] == "snapshot"
            assert message["data"]["station"]["id"] == "CVY001"


def test_websocket_works_when_auth_disabled(make_client) -> None:
    with make_client(enabled=False, bootstrap=False) as client:
        with client.websocket_connect("/ws") as websocket:
            message = websocket.receive_json()
            assert message["type"] == "snapshot"


def test_diagnostics_websocket_requires_login(make_client) -> None:
    with make_client() as client:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/telemetry") as websocket:
                websocket.receive_json()
        assert exc_info.value.code == 4401


def test_diagnostics_websocket_streams_configured_device_only(logged_in) -> None:
    with logged_in.websocket_connect("/ws/telemetry") as websocket:
        first = websocket.receive_json()
        assert first["profile"] == ACTIVE_PROFILE
        assert len(first["containers"]) == 5

        websocket.send_json({"profile": "PI_3B_BASELINE"})
        second = websocket.receive_json()
        assert second["profile"] == ACTIVE_PROFILE
        expected_ram_total = 2.0 if ACTIVE_PROFILE == "UNO_Q_TARGET" else 1.0
        assert second["host_mpu"]["ram_total_gb"] == expected_ram_total
