"""evidence.py — Evidence JPEG storage & local JSONL audit log (§1.2)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)


class EvidenceStore:
    """Best-effort evidence JPEG writer and local audit JSONL logger."""

    def __init__(self, *, evidence_dir: Path, audit_log_path: Path, save_jpegs: bool = True) -> None:
        self._evidence_dir = evidence_dir
        self._audit_log_path = audit_log_path
        self._save_jpegs = save_jpegs

    def save_snapshot(self, *, session_id: str, inspection_id: str, jpeg_bytes: bytes | None) -> str | None:
        if not self._save_jpegs or not jpeg_bytes:
            return None
        try:
            session_dir = self._evidence_dir / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            target = session_dir / f"{inspection_id}.jpg"
            target.write_bytes(jpeg_bytes)
            return str(target)
        except OSError as exc:
            LOGGER.warning("Failed to save evidence JPEG: %s", exc)
            return None

    def append_audit(self, record: dict[str, Any]) -> None:
        try:
            self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        except OSError as exc:
            LOGGER.warning("Failed to append audit record: %s", exc)
