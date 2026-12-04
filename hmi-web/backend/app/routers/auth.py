"""Operator login/logout endpoints for the HMI."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from ..auth import (
    AccountLocked,
    AuthDisabled,
    InvalidCredentials,
    NoAccounts,
)
from ..auth_deps import (
    OptionalUserDep,
    clear_session_cookie,
    set_session_cookie,
)
from ..deps import Services, get_services
from ..schemas import AuthContextInfo, AuthUserInfo, LoginRequest, LoginResponse

router = APIRouter(prefix="/api/auth", tags=["auth"])
ServicesDep = Annotated[Services, Depends(get_services)]


def _info(user: object) -> AuthUserInfo:
    return AuthUserInfo(
        username=getattr(user, "username"),
        display_name=getattr(user, "display_name"),
    )


@router.post("/login", response_model=LoginResponse)
async def login(body: LoginRequest, response: Response, services: ServicesDep) -> LoginResponse:
    try:
        user, token, _expires_at = await services.auth.login(body.username, body.password)
    except AuthDisabled as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except NoAccounts as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except AccountLocked as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from exc
    except InvalidCredentials as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    set_session_cookie(response, services.settings, token)
    return LoginResponse(user=_info(user))


@router.post("/logout")
async def logout(
    request: Request, response: Response, services: ServicesDep
) -> dict[str, bool]:
    raw = request.cookies.get(services.settings.session_cookie_name)
    await services.auth.revoke_session(raw)
    clear_session_cookie(response, services.settings)
    return {"ok": True}


@router.get("/me", response_model=AuthUserInfo)
async def me(user: OptionalUserDep) -> AuthUserInfo:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return _info(user)


@router.get("/context", response_model=AuthContextInfo)
async def context(services: ServicesDep) -> AuthContextInfo:
    count = await services.auth.count_users()
    return AuthContextInfo(
        station_id=services.settings.station_id,
        station_name=services.settings.station_name,
        auth_enabled=services.settings.auth_enabled,
        accounts_configured=count > 0,
    )
