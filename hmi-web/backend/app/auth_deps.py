"""FastAPI dependencies and cookie helpers for HMI authentication."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, Response, WebSocket, status

from .auth import AuthUser
from .config import Settings
from .deps import Services, get_services, get_ws_services


async def optional_user(request: Request) -> AuthUser | None:
    services = get_services(request)
    token = request.cookies.get(services.settings.session_cookie_name)
    return await services.auth.resolve_session(token)


async def require_user(request: Request) -> AuthUser:
    services = get_services(request)
    token = request.cookies.get(services.settings.session_cookie_name)
    user = await services.auth.resolve_session(token)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


UserDep = Annotated[AuthUser, Depends(require_user)]
OptionalUserDep = Annotated[AuthUser | None, Depends(optional_user)]


def set_session_cookie(response: Response, settings: Settings, raw_token: str) -> None:
    """Set a browser-session cookie (no Max-Age/Expires) for the HMI."""
    response.set_cookie(
        key=settings.session_cookie_name,
        value=raw_token,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


async def websocket_user(websocket: WebSocket) -> tuple[AuthUser | None, str | None]:
    """Resolve the cookie for a WebSocket handshake; returns (user, raw token)."""
    services = get_ws_services(websocket)
    token = websocket.cookies.get(services.settings.session_cookie_name)
    user = await services.auth.resolve_session(token)
    return user, token


def origin_allowed(websocket: WebSocket, services: Services) -> bool:
    """Reject cross-site WebSocket handshakes.

    Browsers always send ``Origin`` for WebSocket handshakes.  When it is
    absent (non-browser client/tests) the cookie check still applies.
    """
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    if origin in services.settings.cors_origins:
        return True
    host = websocket.headers.get("host")
    if not host:
        return False
    return urlsplit(origin).netloc == host
