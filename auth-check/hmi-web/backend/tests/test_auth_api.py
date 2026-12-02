"""API-level tests for login, logout, protection and operator identity."""

from __future__ import annotations

import pytest

from tests.conftest import PASSWORD


def test_health_is_public(make_client) -> None:
    with make_client() as client:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/system"),
        ("get", "/api/state"),
        ("get", "/api/logs"),
        ("get", "/api/settings"),
        ("get", "/api/camera/status"),
        ("post", "/api/commands"),
    ],
)
def test_protected_endpoints_require_login(make_client, method: str, path: str) -> None:
    with make_client() as client:
        response = (
            client.post(path, json={})
            if method == "post"
            else client.get(path)
        )
        assert response.status_code == 401, response.text


def test_login_sets_session_cookie_and_identity(make_client) -> None:
    with make_client() as client:
        context = client.get("/api/auth/context")
        assert context.status_code == 200
        assert context.json() == {
            "station_id": "CVY001",
            "station_name": "PCB Inspection Conveyor",
            "auth_enabled": True,
            "accounts_configured": True,
        }

        response = client.post(
            "/api/auth/login", json={"username": "alice", "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "user": {"username": "alice", "display_name": "Alice"}
        }
        set_cookie = response.headers["set-cookie"].lower()
        assert "httponly" in set_cookie
        assert "samesite=lax" in set_cookie
        assert "max-age" not in set_cookie
        assert "expires" not in set_cookie

        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["display_name"] == "Alice"

        system = client.get("/api/system")
        assert system.status_code == 200
        assert system.json()["operator"] == "Alice"

        for path in ("/api/state", "/api/logs", "/api/settings", "/api/camera/status"):
            assert client.get(path).status_code == 200, path


def test_login_failures_are_generic(make_client) -> None:
    with make_client() as client:
        unknown = client.post(
            "/api/auth/login", json={"username": "nobody", "password": "whatever"}
        )
        wrong = client.post(
            "/api/auth/login", json={"username": "alice", "password": "wrong-password"}
        )
        assert unknown.status_code == 401
        assert wrong.status_code == 401
        assert unknown.json()["detail"] == wrong.json()["detail"]


def test_lockout_after_repeated_failures(make_client) -> None:
    with make_client() as client:
        for _ in range(5):
            response = client.post(
                "/api/auth/login", json={"username": "alice", "password": "wrong-password"}
            )
            assert response.status_code == 401
        locked = client.post(
            "/api/auth/login", json={"username": "alice", "password": PASSWORD}
        )
        assert locked.status_code == 429
        assert "Retry-After" in locked.headers


def test_logout_revokes_session(make_client) -> None:
    with make_client() as client:
        assert (
            client.post(
                "/api/auth/login", json={"username": "alice", "password": PASSWORD}
            ).status_code
            == 200
        )
        assert client.get("/api/system").status_code == 200
        logout = client.post("/api/auth/logout")
        assert logout.status_code == 200
        assert client.get("/api/system").status_code == 401
        assert client.get("/api/auth/me").status_code == 401


def test_no_accounts_is_a_503_not_a_default_password(make_client) -> None:
    with make_client(bootstrap=False) as client:
        context = client.get("/api/auth/context")
        assert context.status_code == 200
        assert context.json()["accounts_configured"] is False
        response = client.post(
            "/api/auth/login", json={"username": "alice", "password": "anything"}
        )
        assert response.status_code == 503


def test_disabled_user_cannot_log_in(make_client) -> None:
    with make_client(
        bootstrap=False, users=(("bob", "Bob", "correct-horse", True),)
    ) as client:
        response = client.post(
            "/api/auth/login", json={"username": "bob", "password": "correct-horse"}
        )
        assert response.status_code == 401


def test_auth_disabled_is_break_glass(make_client) -> None:
    with make_client(enabled=False, bootstrap=False) as client:
        assert client.get("/api/system").status_code == 200
        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json() == {"username": "anonymous", "display_name": "Operator"}
        response = client.post(
            "/api/auth/login", json={"username": "alice", "password": PASSWORD}
        )
        assert response.status_code == 400


def test_command_uses_logged_in_operator(make_client, monkeypatch) -> None:
    from app.commands import CommandPublisher

    captured: dict[str, object] = {}

    async def fake_send(self, action, parameters=None, *, operator=None):  # noqa: ANN001
        captured.update(action=action, operator=operator)
        return "cmd-1"

    monkeypatch.setattr(CommandPublisher, "send", fake_send)
    with make_client() as client:
        assert (
            client.post(
                "/api/auth/login", json={"username": "alice", "password": PASSWORD}
            ).status_code
            == 200
        )
        response = client.post("/api/commands", json={"action": "start", "confirmed": True})
        assert response.status_code == 200, response.text
        assert captured == {"action": "start", "operator": "Alice"}
