"""Authentication policy for the HMI gateway.

The service owns password verification, lockout policy, session issuance and
session resolution.  It is intentionally independent of FastAPI so it can be
unit-tested and reused by the provisioning CLI.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass

from .auth_store import (
    AuthStore,
    UserRecord,
    hash_password,
    hash_session_token,
    needs_rehash,
    new_session_token,
    verify_password,
)
from .config import Settings

LOGGER = logging.getLogger("eaa.hmi.auth")

MIN_PASSWORD_LENGTH = 8


class AuthError(Exception):
    """Base class for authentication failures with a stable HTTP mapping."""


class AuthDisabled(AuthError):
    pass


class NoAccounts(AuthError):
    pass


class InvalidCredentials(AuthError):
    pass


class AccountLocked(AuthError):
    def __init__(self, retry_after_s: int) -> None:
        super().__init__(f"Account locked for {retry_after_s}s")
        self.retry_after_s = retry_after_s


@dataclass(frozen=True, slots=True)
class AuthUser:
    username: str
    display_name: str
    user_id: int | None = None

    @property
    def is_anonymous(self) -> bool:
        return self.user_id is None


class AuthService:
    """Credential and session service; disabled mode is a break-glass path."""

    def __init__(
        self,
        settings: Settings,
        store: AuthStore | None,
    ) -> None:
        self._settings = settings
        self._store = store

    @property
    def enabled(self) -> bool:
        return self._settings.auth_enabled and self._store is not None

    @property
    def store(self) -> AuthStore | None:
        return self._store

    @classmethod
    async def create(cls, settings: Settings) -> AuthService:
        if not settings.auth_enabled:
            LOGGER.warning(
                "AUTH DISABLED (EAA_HMI_AUTH_ENABLED=false): every API/WebSocket "
                "client is treated as the configured operator. Do not run this in production."
            )
            return cls(settings, None)
        store = AuthStore(settings.auth_db_path, iterations=settings.password_iterations)
        await store.connect()
        return cls(settings, store)

    async def close(self) -> None:
        if self._store is not None:
            await self._store.close()

    def anonymous_user(self) -> AuthUser:
        return AuthUser(username="anonymous", display_name=self._settings.operator_name)

    async def count_users(self) -> int:
        if self._store is None:
            return 0
        return await self._store.count_users()

    async def bootstrap_from_env(self) -> bool:
        """Create one real DB account from bootstrap env vars when the DB is empty.

        Returns True when an account was created.  The password is never
        logged and is not retained by the service.
        """
        if self._store is None:
            return False
        username = os.getenv("EAA_HMI_BOOTSTRAP_USER", "").strip()
        password = os.getenv("EAA_HMI_BOOTSTRAP_PASSWORD", "")
        if not username or not password:
            return False
        if await self._store.count_users() > 0:
            return False
        if len(password) < MIN_PASSWORD_LENGTH:
            LOGGER.error(
                "Refusing bootstrap account %r: EAA_HMI_BOOTSTRAP_PASSWORD must be at least %d characters",
                username,
                MIN_PASSWORD_LENGTH,
            )
            return False
        display_name = os.getenv("EAA_HMI_BOOTSTRAP_NAME", "").strip() or username
        await self._store.create_user(username, display_name, password)
        LOGGER.warning(
            "Created bootstrap operator account %r. Remove EAA_HMI_BOOTSTRAP_* "
            "environment variables and use `python -m app.auth_cli` for further provisioning.",
            username,
        )
        return True

    async def authenticate(self, username: str, password: str) -> UserRecord:
        if not self.enabled or self._store is None:
            raise AuthDisabled("Authentication is disabled")
        if await self._store.count_users() == 0:
            raise NoAccounts("No operator accounts are provisioned")
        user = await self._store.get_user_by_username(username)
        if user is None:
            # Equalise timing with the normal verification path.
            await asyncio.to_thread(
                hash_password, password, iterations=self._store.iterations
            )
            raise InvalidCredentials("Invalid username or password")
        if user.disabled:
            await asyncio.to_thread(
                hash_password, password, iterations=self._store.iterations
            )
            raise InvalidCredentials("Invalid username or password")
        now = time.time()
        if user.locked_until is not None and user.locked_until > now:
            raise AccountLocked(max(1, int(user.locked_until - now)))
        valid = await asyncio.to_thread(verify_password, password, user.password_hash)
        if not valid:
            await self._store.record_failure(user.id)
            raise InvalidCredentials("Invalid username or password")
        if needs_rehash(user.password_hash, iterations=self._store.iterations):
            await self._store.set_password(user.username, password, rehash_only=True)
        await self._store.record_success(user.id)
        return user

    async def login(self, username: str, password: str) -> tuple[AuthUser, str, float]:
        """Authenticate and issue a fresh session; returns (user, raw token, expiry)."""
        if self._store is None:
            raise AuthDisabled("Authentication is disabled")
        user = await self.authenticate(username, password)
        await self._store.revoke_user_sessions(user.id)
        raw_token = new_session_token()
        expires_at = time.time() + self._settings.session_ttl_s
        await self._store.create_session(user.id, hash_session_token(raw_token), expires_at)
        return (
            AuthUser(username=user.username, display_name=user.display_name, user_id=user.id),
            raw_token,
            expires_at,
        )

    async def resolve_session(self, raw_token: str | None, *, touch: bool = True) -> AuthUser | None:
        if not self.enabled:
            return self.anonymous_user()
        if not raw_token or self._store is None:
            return None
        user = await self._store.resolve_session(hash_session_token(raw_token), touch=touch)
        if user is None:
            return None
        return AuthUser(username=user.username, display_name=user.display_name, user_id=user.id)

    async def revoke_session(self, raw_token: str | None) -> None:
        if raw_token and self._store is not None:
            await self._store.revoke_session(hash_session_token(raw_token))
