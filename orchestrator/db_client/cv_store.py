"""cv_store.py — Durable SQLite WAL store for CV inspections, outbox flags & event_id deduplication."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from db_client.database import Database


class CvInspectionStore:
    """Transactional persistence for CV stop requests, verdicts, and outbox flags.

    Implements §6.1 & §6.2:
    - Stop requests are durably persisted BEFORE ``ACK_STOP`` is sent.
    - Verdicts are durably persisted BEFORE HMI publish or automatic ``RESUME``.
    - Independent ``hmi_sent`` and ``fsm_sent`` flags (no ``tts_sent`` column).
    - Recording consumed ``event_id`` and committing ``fsm_sent = 1`` execute in
      the SAME SQLite transaction as the FSM transition callback.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def persist_stop_request(
        self,
        *,
        inspection_id: str,
        session_id: str,
        event_id: str,
        seq: int,
        payload: dict[str, Any],
    ) -> None:
        conn = self._db.connection
        now = time.time()
        payload_json = json.dumps(payload, separators=(",", ":"))
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await conn.execute(
                """
                INSERT INTO cv_inspections (
                    inspection_id, session_id, stop_event_id, stop_seq,
                    payload_json, hmi_sent, fsm_sent, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                ON CONFLICT(inspection_id) DO NOTHING
                """,
                (inspection_id, session_id, event_id, seq, payload_json, now, now),
            )
            await conn.execute("COMMIT")
        except BaseException:
            await conn.execute("ROLLBACK")
            raise

    async def persist_verdict(
        self,
        *,
        inspection_id: str,
        session_id: str,
        event_id: str,
        seq: int,
        verdict: str,
        reason: str | None,
        payload: dict[str, Any],
    ) -> None:
        conn = self._db.connection
        now = time.time()
        payload_json = json.dumps(payload, separators=(",", ":"))
        await conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = await conn.execute(
                """
                UPDATE cv_inspections
                   SET verdict_event_id = ?,
                       verdict_seq = ?,
                       verdict = ?,
                       reason = ?,
                       payload_json = ?,
                       updated_at = ?
                 WHERE inspection_id = ? AND session_id = ?
                """,
                (event_id, seq, verdict, reason, payload_json, now, inspection_id, session_id),
            )
            if cursor.rowcount == 0:
                await conn.execute(
                    """
                    INSERT INTO cv_inspections (
                        inspection_id, session_id, stop_event_id, stop_seq,
                        verdict_event_id, verdict_seq, verdict, reason,
                        payload_json, hmi_sent, fsm_sent, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (
                        inspection_id,
                        session_id,
                        event_id,
                        seq,
                        event_id,
                        seq,
                        verdict,
                        reason,
                        payload_json,
                        now,
                        now,
                    ),
                )
            await conn.execute("COMMIT")
        except BaseException:
            await conn.execute("ROLLBACK")
            raise

    async def mark_hmi_sent(self, inspection_id: str) -> None:
        conn = self._db.connection
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await conn.execute(
                "UPDATE cv_inspections SET hmi_sent = 1, updated_at = ? WHERE inspection_id = ?",
                (time.time(), inspection_id),
            )
            await conn.execute("COMMIT")
        except BaseException:
            await conn.execute("ROLLBACK")
            raise

    async def commit_fsm_transition_and_dedup(
        self,
        *,
        event_id: str,
        inspection_id: str,
        action: str,
        apply_fsm: Callable[[], Awaitable[bool]],
    ) -> bool:
        """Atomically check/record ``event_id`` deduplication, run ``apply_fsm``, and set ``fsm_sent = 1``.

        Returns ``False`` if ``event_id`` was already consumed (crash-replay dedup).
        """
        conn = self._db.connection
        now = time.time()
        await conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = await conn.execute(
                "SELECT 1 FROM cv_consumed_events WHERE event_id = ?",
                (event_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is not None:
                await conn.execute("ROLLBACK")
                return False

            applied = await apply_fsm()
            if not applied:
                await conn.execute("ROLLBACK")
                return False

            await conn.execute(
                "INSERT INTO cv_consumed_events (event_id, action, consumed_at) VALUES (?, ?, ?)",
                (event_id, action, now),
            )
            await conn.execute(
                "UPDATE cv_inspections SET fsm_sent = 1, updated_at = ? WHERE inspection_id = ?",
                (now, inspection_id),
            )
            await conn.execute("COMMIT")
            return True
        except BaseException:
            await conn.execute("ROLLBACK")
            raise

    async def is_event_consumed(self, event_id: str) -> bool:
        cursor = await self._db.connection.execute(
            "SELECT 1 FROM cv_consumed_events WHERE event_id = ?",
            (event_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return row is not None

    async def get_inspection(self, inspection_id: str) -> dict[str, Any] | None:
        cursor = await self._db.connection.execute(
            """
            SELECT inspection_id, session_id, stop_event_id, stop_seq,
                   verdict_event_id, verdict_seq, verdict, reason,
                   hmi_sent, fsm_sent, created_at, updated_at
              FROM cv_inspections
             WHERE inspection_id = ?
            """,
            (inspection_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        return {
            "inspection_id": row[0],
            "session_id": row[1],
            "stop_event_id": row[2],
            "stop_seq": row[3],
            "verdict_event_id": row[4],
            "verdict_seq": row[5],
            "verdict": row[6],
            "reason": row[7],
            "hmi_sent": row[8],
            "fsm_sent": row[9],
            "created_at": row[10],
            "updated_at": row[11],
        }

    async def list_unsent_hmi(self, *, limit: int = 50) -> list[tuple[str, dict[str, Any]]]:
        """Return ``(inspection_id, payload)`` pairs where verdict exists and ``hmi_sent = 0``."""
        cursor = await self._db.connection.execute(
            """
            SELECT inspection_id, payload_json
              FROM cv_inspections
             WHERE verdict IS NOT NULL AND hmi_sent = 0
             ORDER BY created_at ASC
             LIMIT ?
            """,
            (int(limit),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [(str(r[0]), json.loads(str(r[1]))) for r in rows]
