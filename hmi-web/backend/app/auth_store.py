"""SQLite persistence for HMI operator accounts and login sessions.

Stored in the shared SQLite WAL database (``edge_system.db`` by default,
alongside ``telemetry_events``) so there is a single ``aiosqlite`` database
file for the entire edge system.

Security properties:

* Passwords are stored as PBKDF2-HMAC-SHA256 hashes with a per-user random salt.
* Session cookies carry a high-entropy token; only its SHA-256 digest is stored,
  so a leaked database cannot be replayed as a live session.
* Failed login counters and lockout deadlines are persisted, so a restart does
  not reset brute-force protection.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

LOGGER = logging.getLogger("eaa.hmi.auth_store")

ALGORITHM = "pbkdf2_sha256"
SALT_BYTES = 16
KEY_BYTES = 32
DEFAULT_ITERATIONS = 600_000
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 60.0
SESSION_TOUCH_INTERVAL_S = 60.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name    TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    disabled        INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    failed_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
    locked_until    REAL,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    last_login_at   REAL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL,
    last_seen_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS ix_sessions_expires ON sessions(expires_at);
"""


@dataclass(frozen=True, slots=True)
class UserRecord:
    id: int
    username: str
    display_name: str
    password_hash: str
    disabled: bool
    failed_attempts: int
    locked_until: float | None
    created_at: float
    updated_at: float
    last_login_at: float | None


def hash_password(
    password: str,
    *,
    iterations: int = DEFAULT_ITERATIONS,
    salt: bytes | None = None,
) -> str:
    """Return ``pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>``."""
    if iterations <= 0:
        raise ValueError("iterations must be positive")
    salt = salt if salt is not None else secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, KEY_BYTES)
    return "$".join(
        (
            ALGORITHM,
            str(iterations),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        )
    )


def verify_password(password: str, encoded: str) -> bool:
    """Constant-time verification of an encoded PBKDF2 hash."""
    try:
        algorithm, raw_iterations, raw_salt, raw_hash = encoded.split("$", 3)
        if algorithm != ALGORITHM:
            return False
        iterations = int(raw_iterations)
        if iterations <= 0:
            return False
        salt = base64.b64decode(raw_salt.encode("ascii"), validate=True)
        expected = base64.b64decode(raw_hash.encode("ascii"), validate=True)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, len(expected))
    return hmac.compare_digest(actual, expected)


def needs_rehash(encoded: str, *, iterations: int) -> bool:
    try:
        algorithm, raw_iterations, _, _ = encoded.split("$", 3)
        return algorithm != ALGORITHM or int(raw_iterations) < iterations
    except (ValueError, TypeError):
        return True


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


class AuthStore:
    """Async SQLite store for operator accounts and sessions."""

    def __init__(self, path: Path, *, iterations: int = DEFAULT_ITERATIONS) -> None:
        if iterations <= 0:
            raise ValueError("iterations must be positive")
        self._path = Path(path).expanduser()
        self._iterations = iterations
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    @property
    def iterations(self) -> int:
        return self._iterations

    @property
    def path(self) -> Path:
        return self._path

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path)
        try:
            # Password hashes and session digests must not be world-readable.
            self._path.chmod(0o600)
        except OSError:
            LOGGER.warning("Could not restrict permissions on auth DB %s", self._path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.executescript(_SCHEMA)
        await conn.commit()
        self._conn = conn
        await self.purge_expired_sessions()

    async def close(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is not None:
            await conn.close()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("AuthStore is not connected")
        return self._conn

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    async def count_users(self) -> int:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT COUNT(*) FROM users")
            row = await cur.fetchone()
            await cur.close()
        return int(row[0]) if row else 0

    async def get_user_by_username(self, username: str) -> UserRecord | None:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                (username.strip(),),
            )
            row = await cur.fetchone()
            await cur.close()
        return _to_user(row) if row else None

    async def create_user(
        self,
        username: str,
        display_name: str,
        password: str,
        *,
        disabled: bool = False,
    ) -> UserRecord:
        username = username.strip()
        display_name = display_name.strip() or username
        if not username:
            raise ValueError("username cannot be empty")
        encoded = await asyncio.to_thread(hash_password, password, iterations=self._iterations)
        now = time.time()
        conn = self._require_conn()
        async with self._lock:
            try:
                cur = await conn.execute(
                    """
                    INSERT INTO users (
                        username, display_name, password_hash, disabled,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (username, display_name, encoded, int(disabled), now, now),
                )
                await conn.commit()
            except aiosqlite.IntegrityError as exc:
                raise ValueError(f"username {username!r} already exists") from exc
            user_id = cur.lastrowid
            await cur.close()
            cur = await conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
            row = await cur.fetchone()
            await cur.close()
        if row is None:  # pragma: no cover - insert succeeded
            raise RuntimeError("failed to read back newly created user")
        return _to_user(row)

    async def set_password(self, username: str, password: str, *, rehash_only: bool = False) -> bool:
        encoded = await asyncio.to_thread(hash_password, password, iterations=self._iterations)
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE username = ? COLLATE NOCASE",
                (encoded, time.time(), username.strip()),
            )
            await conn.commit()
            changed = cur.rowcount > 0
            await cur.close()
            if changed and not rehash_only:
                await conn.execute(
                    "DELETE FROM sessions WHERE user_id IN "
                    "(SELECT id FROM users WHERE username = ? COLLATE NOCASE)",
                    (username.strip(),),
                )
                await conn.commit()
        return changed

    async def set_disabled(self, username: str, disabled: bool) -> bool:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "UPDATE users SET disabled = ?, updated_at = ? WHERE username = ? COLLATE NOCASE",
                (int(disabled), time.time(), username.strip()),
            )
            await conn.commit()
            changed = cur.rowcount > 0
            await cur.close()
            if changed and disabled:
                await conn.execute(
                    "DELETE FROM sessions WHERE user_id IN "
                    "(SELECT id FROM users WHERE username = ? COLLATE NOCASE)",
                    (username.strip(),),
                )
                await conn.commit()
        return changed

    async def list_users(self) -> list[UserRecord]:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT * FROM users ORDER BY username COLLATE NOCASE")
            rows = await cur.fetchall()
            await cur.close()
        return [_to_user(row) for row in rows]

    async def record_failure(
        self,
        user_id: int,
        *,
        threshold: int = MAX_FAILED_ATTEMPTS,
        lockout_s: float = LOCKOUT_SECONDS,
    ) -> None:
        conn = self._require_conn()
        now = time.time()
        async with self._lock:
            cur = await conn.execute(
                "SELECT failed_attempts FROM users WHERE id = ?",
                (user_id,),
            )
            row = await cur.fetchone()
            await cur.close()
            if row is None:
                return
            attempts = int(row[0]) + 1
            locked_until = now + lockout_s if attempts >= threshold else None
            await conn.execute(
                "UPDATE users SET failed_attempts = ?, locked_until = ?, updated_at = ? WHERE id = ?",
                (attempts, locked_until, now, user_id),
            )
            await conn.commit()

    async def record_success(self, user_id: int) -> None:
        conn = self._require_conn()
        now = time.time()
        async with self._lock:
            await conn.execute(
                """
                UPDATE users
                   SET failed_attempts = 0, locked_until = NULL,
                       last_login_at = ?, updated_at = ?
                 WHERE id = ?
                """,
                (now, now, user_id),
            )
            await conn.commit()

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    async def create_session(self, user_id: int, token_hash: str, expires_at: float) -> None:
        conn = self._require_conn()
        now = time.time()
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (token_hash, user_id, now, expires_at, now),
            )
            await conn.commit()

    async def resolve_session(self, token_hash: str, *, touch: bool = True) -> UserRecord | None:
        conn = self._require_conn()
        now = time.time()
        async with self._lock:
            cur = await conn.execute(
                """
                SELECT u.*, s.expires_at AS session_expires_at, s.last_seen_at AS session_last_seen
                  FROM sessions AS s
                  JOIN users AS u ON u.id = s.user_id
                 WHERE s.token_hash = ?
                """,
                (token_hash,),
            )
            row = await cur.fetchone()
            await cur.close()
            if row is None:
                return None
            if float(row["session_expires_at"]) <= now or bool(row["disabled"]):
                await conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                await conn.commit()
                return None
            if touch and now - float(row["session_last_seen"]) >= SESSION_TOUCH_INTERVAL_S:
                await conn.execute(
                    "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                    (now, token_hash),
                )
                await conn.commit()
        return _to_user(row)

    async def revoke_session(self, token_hash: str) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            await conn.commit()

    async def revoke_user_sessions(self, user_id: int) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            await conn.commit()

    async def purge_expired_sessions(self) -> list[str]:
        conn = self._require_conn()
        now = time.time()
        async with self._lock:
            cur = await conn.execute(
                "SELECT token_hash FROM sessions WHERE expires_at <= ?",
                (now,),
            )
            rows = await cur.fetchall()
            await cur.close()
            hashes = [str(row[0]) for row in rows]
            if hashes:
                await conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
                await conn.commit()
        return hashes


def _to_user(row: aiosqlite.Row) -> UserRecord:
    return UserRecord(
        id=int(row["id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        password_hash=str(row["password_hash"]),
        disabled=bool(row["disabled"]),
        failed_attempts=int(row["failed_attempts"]),
        locked_until=float(row["locked_until"]) if row["locked_until"] is not None else None,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        last_login_at=float(row["last_login_at"]) if row["last_login_at"] is not None else None,
    )
