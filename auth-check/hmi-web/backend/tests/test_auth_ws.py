"""WebSocket authentication tests."""

from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.conftest import PASSWORD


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
