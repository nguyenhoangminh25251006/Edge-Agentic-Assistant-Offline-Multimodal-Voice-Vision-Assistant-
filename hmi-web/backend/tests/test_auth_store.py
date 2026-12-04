"""Unit tests for the HMI auth SQLite store and password hashing."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from app.auth_store import (
    AuthStore,
    hash_password,
    hash_session_token,
    needs_rehash,
    verify_password,
)


def test_password_hash_roundtrip() -> None:
    encoded = hash_password("correct-horse", iterations=1000)
    assert encoded.startswith("pbkdf2_sha256$1000$")
    assert verify_password("correct-horse", encoded)
    assert not verify_password("wrong", encoded)


def test_hash_uses_unique_salt() -> None:
    assert hash_password("same", iterations=1000) != hash_password("same", iterations=1000)


def test_needs_rehash() -> None:
    encoded = hash_password("pw", iterations=1000)
    assert needs_rehash(encoded, iterations=2000)
    assert not needs_rehash(encoded, iterations=1000)
    assert needs_rehash("garbage", iterations=1000)


@pytest.mark.asyncio
async def test_create_and_fetch_user(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.db", iterations=1000)
    await store.connect()
    try:
        user = await store.create_user("alice", "Alice", "correct-horse")
        assert user.username == "alice"
        assert user.display_name == "Alice"
        assert not user.disabled
        fetched = await store.get_user_by_username("ALICE")
        assert fetched is not None and fetched.id == user.id
        assert await store.count_users() == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_duplicate_username_rejected(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.db", iterations=1000)
    await store.connect()
    try:
        await store.create_user("alice", "Alice", "correct-horse")
        with pytest.raises(ValueError):
            await store.create_user("ALICE", "Other", "correct-horse")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_lockout_after_failures(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.db", iterations=1000)
    await store.connect()
    try:
        user = await store.create_user("alice", "Alice", "correct-horse")
        for _ in range(5):
            await store.record_failure(user.id)
        locked = await store.get_user_by_username("alice")
        assert locked is not None
        assert locked.failed_attempts == 5
        assert locked.locked_until is not None
        assert locked.locked_until > time.time()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_session_lifecycle_and_expiry(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.db", iterations=1000)
    await store.connect()
    try:
        user = await store.create_user("alice", "Alice", "correct-horse")
        raw = "test-token"
        await store.create_session(user.id, hash_session_token(raw), time.time() + 60)
        resolved = await store.resolve_session(hash_session_token(raw))
        assert resolved is not None and resolved.id == user.id

        await store.revoke_session(hash_session_token(raw))
        assert await store.resolve_session(hash_session_token(raw)) is None

        expired = "expired-token"
        await store.create_session(user.id, hash_session_token(expired), time.time() - 1)
        assert await store.resolve_session(hash_session_token(expired)) is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_disabled_user_invalidates_session(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.db", iterations=1000)
    await store.connect()
    try:
        user = await store.create_user("alice", "Alice", "correct-horse")
        raw = "test-token"
        await store.create_session(user.id, hash_session_token(raw), time.time() + 60)
        assert await store.set_disabled("alice", True)
        assert await store.resolve_session(hash_session_token(raw)) is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_password_reset_revokes_sessions(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "auth.db", iterations=1000)
    await store.connect()
    try:
        user = await store.create_user("alice", "Alice", "correct-horse")
        raw = "test-token"
        await store.create_session(user.id, hash_session_token(raw), time.time() + 60)
        assert await store.set_password("alice", "new-password")
        assert await store.resolve_session(hash_session_token(raw)) is None
        fetched = await store.get_user_by_username("alice")
        assert fetched is not None and verify_password("new-password", fetched.password_hash)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_shared_edge_database_coexists_with_orchestrator(tmp_path: Path) -> None:
    """AuthStore and orchestrator Database share one SQLite WAL file without conflict."""
    import sys
    orchestrator_dir = Path(__file__).resolve().parents[3] / "orchestrator"
    if str(orchestrator_dir) not in sys.path:
        sys.path.insert(0, str(orchestrator_dir))
    from db_client.database import Database

    shared_db = tmp_path / "edge_system.db"

    # AuthStore opens/creates first, then orchestrator Database connects and migrates
    store = AuthStore(shared_db, iterations=1000)
    await store.connect()
    db = Database(shared_db)
    await db.connect()
    try:
        user = await store.create_user("alice", "Alice", "correct-horse")
        assert user.username == "alice"
        assert await db.health_check()
        cur = await db.connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        tables = {row[0] for row in await cur.fetchall()}
        await cur.close()
        assert {"telemetry_events", "users", "sessions"}.issubset(tables)
    finally:
        await db.close()
        await store.close()
