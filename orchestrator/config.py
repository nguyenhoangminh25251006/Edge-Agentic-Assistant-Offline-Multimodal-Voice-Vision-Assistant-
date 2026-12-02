"""config.py — Unified configuration settings for the EAA orchestrator.

Combines control-plane settings (OrchestratorSettings: FSM, Safety Arbiter,
MCU Bridge) and event-plane settings (Settings: EventRouter, TelemetryRingBuffer,
SQLite WAL persistence & retention).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from constants.zmq_topics import default_ipc_dir
from schemas.events import EventType
from schemas.telemetry import RetentionPolicy

DEFAULT_PERSIST_EVENT_TYPES: frozenset[EventType] = frozenset(
    {EventType.STT_INTENT, EventType.UI_COMMAND}
)

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "edge_system.db"

# When True, orchestrator skips writing events to SQLite.
DEV_MODE = False


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    return default if raw is None or raw == "" else int(raw)


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    return default if raw is None or raw == "" else float(raw)


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class OrchestratorSettings:
    """Runtime configuration for FSMEngine, SafetyInvariantArbiter, and McuBridgeWorker."""

    # FSM settings
    anti_flap_lockout_s: float = 5.0
    initial_state: str = "idle"

    # Arbiter invariants and thresholds
    max_current_ma: float = 2500.0
    max_temp_celsius: float = 80.0
    min_speed_mms: int = 50
    max_speed_mms: int = 500
    min_stt_confidence: float = 0.80
    max_intent_age_ms: int = 2000

    # Bridge timing and transport
    heartbeat_interval_s: float = 0.1
    hello_retry_interval_s: float = 0.5
    stale_threshold_ms: float = 250.0
    lost_threshold_ms: float = 500.0
    default_ttl_ms: int = 500

    # Transport profile ("socket" | "pipe" | "mock")
    transport_profile: str = "socket"
    socket_path: str = str(default_ipc_dir() / "mcu.sock")
    tcp_host: str = "127.0.0.1"
    tcp_port: int = 5570
    uart_device: str = "/dev/ttyHS1"
    uart_baud: int = 115200

    # General
    log_level: str = "INFO"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OrchestratorSettings:
        valid_keys = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> OrchestratorSettings:
        """Load settings from environment variables prefixed with EAA_."""
        values = os.environ if env is None else env
        prefix = "EAA_"
        kwargs: dict[str, Any] = {}

        if val := values.get(f"{prefix}ANTI_FLAP_LOCKOUT_S"):
            kwargs["anti_flap_lockout_s"] = float(val)
        if val := values.get(f"{prefix}INITIAL_STATE"):
            kwargs["initial_state"] = val
        if val := values.get(f"{prefix}MAX_CURRENT_MA"):
            kwargs["max_current_ma"] = float(val)
        if val := values.get(f"{prefix}MAX_TEMP_CELSIUS"):
            kwargs["max_temp_celsius"] = float(val)
        if val := values.get(f"{prefix}MIN_SPEED_MMS"):
            kwargs["min_speed_mms"] = int(val)
        if val := values.get(f"{prefix}MAX_SPEED_MMS"):
            kwargs["max_speed_mms"] = int(val)
        if val := values.get(f"{prefix}MIN_STT_CONFIDENCE"):
            kwargs["min_stt_confidence"] = float(val)
        if val := values.get(f"{prefix}MAX_INTENT_AGE_MS"):
            kwargs["max_intent_age_ms"] = int(val)
        if val := values.get(f"{prefix}HEARTBEAT_INTERVAL_S"):
            kwargs["heartbeat_interval_s"] = float(val)
        if val := values.get(f"{prefix}HELLO_RETRY_INTERVAL_S"):
            kwargs["hello_retry_interval_s"] = float(val)
        if val := values.get(f"{prefix}STALE_THRESHOLD_MS"):
            kwargs["stale_threshold_ms"] = float(val)
        if val := values.get(f"{prefix}LOST_THRESHOLD_MS"):
            kwargs["lost_threshold_ms"] = float(val)
        if val := values.get(f"{prefix}DEFAULT_TTL_MS"):
            kwargs["default_ttl_ms"] = int(val)
        if val := values.get(f"{prefix}TRANSPORT_PROFILE"):
            kwargs["transport_profile"] = val
        if val := values.get(f"{prefix}SOCKET_PATH"):
            kwargs["socket_path"] = val
        if val := values.get(f"{prefix}TCP_HOST"):
            kwargs["tcp_host"] = val
        if val := values.get(f"{prefix}TCP_PORT"):
            kwargs["tcp_port"] = int(val)
        if val := values.get(f"{prefix}UART_DEVICE"):
            kwargs["uart_device"] = val
        if val := values.get(f"{prefix}UART_BAUD"):
            kwargs["uart_baud"] = int(val)
        if val := values.get(f"{prefix}LOG_LEVEL"):
            kwargs["log_level"] = val

        return cls(**kwargs)

    @classmethod
    def from_yaml(cls, path: str | Path) -> OrchestratorSettings:
        """Load settings from a YAML file (requires PyYAML)."""
        try:
            import yaml
        except ImportError:
            raise RuntimeError("PyYAML is required to load configuration from YAML files.")

        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return cls.from_dict(data)


@dataclass(frozen=True, slots=True)
class Settings:
    """Environment-backed settings for EventRouter, TelemetryRingBuffer, and SQLite persistence."""

    ipc_dir: Path
    db_path: Path
    ring_capacity: int = 1000
    persistence_queue_capacity: int = 10_000
    batch_size: int = 50
    flush_interval: float = 2.0
    max_retries: int = 3
    retention: RetentionPolicy | None = None
    persist_event_types: frozenset[EventType] = DEFAULT_PERSIST_EVENT_TYPES
    max_message_bytes: int = 1_048_576
    db_journal_size_limit_bytes: int = 4_194_304
    min_free_bytes: int = 0
    dev_mode: bool = DEV_MODE
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if self.ring_capacity <= 0:
            raise ValueError("ring_capacity must be positive")
        if self.persistence_queue_capacity <= 0:
            raise ValueError("persistence_queue_capacity must be positive")
        if self.batch_size <= 0:
            raise ValueError("batch_size must be positive")
        if self.flush_interval <= 0:
            raise ValueError("flush_interval must be positive")
        if self.max_retries < 0:
            raise ValueError("max_retries cannot be negative")
        if self.max_message_bytes <= 0:
            raise ValueError("max_message_bytes must be positive")
        if self.db_journal_size_limit_bytes <= 0:
            raise ValueError("db_journal_size_limit_bytes must be positive")
        if self.min_free_bytes < 0:
            raise ValueError("min_free_bytes cannot be negative")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        values = os.environ if env is None else env

        ipc_raw = values.get("EAA_IPC_DIR")
        ipc_dir = Path(ipc_raw).expanduser() if ipc_raw else default_ipc_dir()
        db_raw = values.get("EAA_DB_PATH")
        db_path = Path(db_raw).expanduser() if db_raw else DEFAULT_DB_PATH

        max_rows_raw = _env_int(values, "EAA_RETENTION_MAX_ROWS", 1_000_000)
        max_age_days = _env_float(values, "EAA_RETENTION_MAX_AGE_DAYS", 7.0)
        retention: RetentionPolicy | None
        if max_rows_raw <= 0 and max_age_days <= 0:
            retention = None
        else:
            retention = RetentionPolicy(
                max_rows=max_rows_raw if max_rows_raw > 0 else None,
                max_age_seconds=max_age_days * 86_400 if max_age_days > 0 else None,
                prune_interval_seconds=_env_float(values, "EAA_PRUNE_INTERVAL_SECONDS", 60.0),
            )

        persist_types = set(DEFAULT_PERSIST_EVENT_TYPES)
        if _env_bool(values, "EAA_PERSIST_CV_FRAMES", False):
            persist_types.add(EventType.CV_FRAME)

        return cls(
            ipc_dir=ipc_dir,
            db_path=db_path,
            ring_capacity=_env_int(values, "EAA_RING_CAPACITY", 1000),
            persistence_queue_capacity=_env_int(values, "EAA_DB_QUEUE_CAPACITY", 10_000),
            batch_size=_env_int(values, "EAA_DB_BATCH_SIZE", 50),
            flush_interval=_env_float(values, "EAA_DB_FLUSH_INTERVAL", 2.0),
            max_retries=_env_int(values, "EAA_DB_MAX_RETRIES", 3),
            retention=retention,
            persist_event_types=frozenset(persist_types),
            max_message_bytes=_env_int(values, "EAA_MAX_MESSAGE_BYTES", 1_048_576),
            db_journal_size_limit_bytes=_env_int(values, "EAA_DB_JOURNAL_LIMIT_BYTES", 4_194_304),
            min_free_bytes=_env_int(values, "EAA_MIN_FREE_BYTES", 0),
            dev_mode=_env_bool(values, "EAA_DEV_MODE", DEV_MODE),
            log_level=values.get("EAA_LOG_LEVEL", "INFO").upper(),
        )


__all__ = [
    "DEFAULT_DB_PATH",
    "DEFAULT_PERSIST_EVENT_TYPES",
    "DEV_MODE",
    "OrchestratorSettings",
    "Settings",
]
