"""hmi_publisher.py — Non-blocking ZeroMQ PUB feed from orchestrator to hmi-web.

Publishes multipart ZeroMQ frames ``[topic_bytes, json_bytes]`` (or 3-part
``[topic_bytes, meta_json_bytes, jpeg_bytes]`` for frames/snapshots) matching
``hmi-web/backend/app/ingest.py`` and ``hmi-web/backend/app/schemas.py``.

All sends use ``zmq.NOBLOCK`` so a slow or disconnected HMI gateway can never
stall the FSM, Safety Arbiter, or MCU Bridge loop.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import zmq

from config import OrchestratorSettings
from constants.zmq_topics import (
    TOPIC_HMI_DIAGNOSTICS,
    TOPIC_HMI_EVENT,
    TOPIC_HMI_FRAME,
    TOPIC_HMI_INSPECTION,
    TOPIC_HMI_SNAPSHOT,
    TOPIC_HMI_STATE,
    TOPIC_HMI_TELEMETRY,
    TOPIC_HMI_VOICE,
    TOPIC_HMI_VOICE_STATUS,
    HmiEndpoints,
)
from schemas.bridge import BridgeHealth, TelemetryFrame
from schemas.events import CVFramePayload
from schemas.fsm import SystemState

LOGGER = logging.getLogger("eaa.hmi_publisher")

# B-03 telemetry flags (MCU -> MPU)
_FLAG_ESTOP_CLOSED = 1 << 0
_FLAG_PE_CLEAR = 1 << 1
_FLAG_FAULT_LATCHED = 1 << 3
_FLAG_MOTOR_ENABLED = 1 << 4
_FLAG_SENSORS_OK = 1 << 5
_FLAG_ENCODER_OK = 1 << 6
_FLAG_LED_ON = 1 << 7

# B-03 temperature sentinel values
_TEMP_NOT_INSTALLED = 0x7FFF
_TEMP_SENSOR_FAULT = 0x7FFE


def _read_linux_mem_mb() -> tuple[float | None, float | None]:
    """Read (used_mb, total_mb) from /proc/meminfo without external dependencies."""
    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    key = parts[0].strip()
                    val = parts[1].strip().split()[0]
                    if val.isdigit():
                        meminfo[key] = int(val)
        total_kb = meminfo.get("MemTotal")
        avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree"))
        if total_kb is None or avail_kb is None:
            return None, None
        total_mb = round(total_kb / 1024.0, 1)
        used_mb = round(max(0.0, (total_kb - avail_kb) / 1024.0), 1)
        return used_mb, total_mb
    except OSError:
        return None, None


def _read_linux_temp_c() -> float | None:
    """Read SoC temperature in °C from thermal_zone0 if available."""
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text(encoding="utf-8").strip()
        val = float(raw)
        return round(val / 1000.0 if val > 200.0 else val, 1)
    except (OSError, ValueError):
        return None


def _read_disk_gb() -> tuple[float | None, float | None]:
    """Read (used_gb, total_gb) for the root filesystem."""
    try:
        usage = shutil.disk_usage("/")
        gb = 1024.0 ** 3
        return round(usage.used / gb, 2), round(usage.total / gb, 2)
    except OSError:
        return None, None


class HmiPublisher:
    """Non-blocking ZeroMQ PUB publisher feeding live state to ``hmi-web``."""

    def __init__(
        self,
        endpoint: str | None = None,
        *,
        ipc_dir: str | Path | None = None,
        enabled: bool = True,
        station_id: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.endpoint = endpoint or HmiEndpoints.default(ipc_dir).hmi_pub
        self._enabled = enabled
        self._station_id = station_id or os.environ.get("EAA_STATION_ID", "CVY001")
        self._logger = logger or LOGGER
        self._context: zmq.Context | None = None
        self._socket: zmq.Socket | None = None
        self._sent = 0
        self._dropped = 0
        self._prev_cpu_totals: tuple[int, int] | None = None
        self._fsm_state: str = "idle"
        self._latched_faults: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def sent_count(self) -> int:
        return self._sent

    @property
    def dropped_count(self) -> int:
        return self._dropped

    def start(self) -> None:
        """Bind the ZeroMQ PUB socket (no-op if disabled or already started)."""
        if not self._enabled or self._socket is not None:
            return
        if self.endpoint.startswith("ipc://"):
            ipc_path = Path(self.endpoint[len("ipc://") :])
            ipc_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._context = zmq.Context()
        sock = self._context.socket(zmq.PUB)
        sock.setsockopt(zmq.SNDHWM, 200)
        sock.setsockopt(zmq.LINGER, 0)
        sock.bind(self.endpoint)
        self._socket = sock
        self._logger.info("HmiPublisher bound to %s", self.endpoint)

    def close(self) -> None:
        """Close the ZeroMQ PUB socket and terminate its context."""
        if self._socket is not None:
            try:
                self._socket.close(linger=0)
            except Exception:
                pass
            self._socket = None
        if self._context is not None:
            try:
                self._context.term()
            except Exception:
                pass
            self._context = None

    def publish(self, topic: str, payload: dict[str, Any]) -> bool:
        """Publish a 2-part ``[topic, json]`` frame non-blockingly."""
        if not self._enabled or self._socket is None:
            return False
        try:
            body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
            self._socket.send_multipart([topic.encode("utf-8"), body], flags=zmq.NOBLOCK)
            self._sent += 1
            return True
        except zmq.Again:
            self._dropped += 1
            self._logger.debug("HMI PUB HWM reached; dropped %s", topic)
            return False
        except (zmq.ZMQError, ValueError, TypeError) as exc:
            self._dropped += 1
            self._logger.warning("HMI publish failed for %s (%s)", topic, exc)
            return False

    def publish_multipart(self, topic: str, meta: dict[str, Any], binary: bytes) -> bool:
        """Publish a 3-part ``[topic, meta_json, bytes]`` frame (e.g. JPEG frame/snapshot)."""
        if not self._enabled or self._socket is None:
            return False
        try:
            meta_bytes = json.dumps(meta, separators=(",", ":"), allow_nan=False).encode("utf-8")
            self._socket.send_multipart(
                [topic.encode("utf-8"), meta_bytes, binary],
                flags=zmq.NOBLOCK,
            )
            self._sent += 1
            return True
        except zmq.Again:
            self._dropped += 1
            return False
        except (zmq.ZMQError, ValueError, TypeError) as exc:
            self._dropped += 1
            self._logger.warning("HMI multipart publish failed for %s (%s)", topic, exc)
            return False

    # ------------------------------------------------------------------
    # Typed helpers aligned with hmi-web/backend/app/schemas.py
    # ------------------------------------------------------------------

    def publish_telemetry(
        self,
        frame: TelemetryFrame,
        *,
        setpoint_mms: int | None = None,
        max_current_ma: float = 2500.0,
        max_temp_c: float = 80.0,
        ambient_temp_c: float | None = None,
        speed_estimated: bool = False,
    ) -> bool:
        """Emit ``hmi.telemetry`` matching ``TelemetrySnapshot``."""
        flags = frame.flags
        estop_closed = bool(flags & _FLAG_ESTOP_CLOSED)
        pe_clear = bool(flags & _FLAG_PE_CLEAR)
        fault_latched = bool(flags & _FLAG_FAULT_LATCHED)
        motor_enabled = bool(flags & _FLAG_MOTOR_ENABLED)
        sensors_ok = bool(flags & _FLAG_SENSORS_OK)
        encoder_ok = bool(flags & _FLAG_ENCODER_OK)
        led_on = bool(flags & _FLAG_LED_ON)

        current_a = round(float(frame.current_ma) / 1000.0, 3)
        current_limit_a = round(float(max_current_ma) / 1000.0, 3)
        load_pct = (
            min(100.0, round((float(frame.current_ma) / max_current_ma) * 100.0, 1))
            if max_current_ma > 0
            else None
        )

        if frame.temp_c10 in (_TEMP_NOT_INSTALLED, _TEMP_SENSOR_FAULT):
            temp_c: float | None = None
            temp_status = "fault"
        else:
            temp_c = round(float(frame.temp_c10) / 10.0, 1)
            temp_status = "fault" if temp_c >= float(max_temp_c) else "ok"

        current_status = "ok" if sensors_ok else "fault"
        encoder_status = "ok" if encoder_ok else "fault"

        other_fault = (not pe_clear) or (not sensors_ok) or (not encoder_ok) or (temp_status == "fault")
        sensors = {
            "motor_driver": "fault" if "motor_driver" in self._latched_faults else "ok",
            "rotary_encoder": encoder_status,
            "photoelectric": "ok" if pe_clear else "fault",
            "current_sensor": current_status,
            "temperature_sensor": temp_status,
        }
        if self._fsm_state in ("jammed", "safety_fault", "recovered", "recovering"):
            for k, v in sensors.items():
                if v == "fault":
                    self._latched_faults.add(k)
            for k in self._latched_faults:
                if k in sensors:
                    sensors[k] = "fault"
        else:
            self._latched_faults.clear()

        payload: dict[str, Any] = {
            "ts": time.time(),
            "belt_speed_mms": float(frame.speed_mms),
            "speed_setpoint_mms": float(
                setpoint_mms if setpoint_mms is not None else frame.setpoint_mms
            ),
            "speed_estimated": speed_estimated,
            "motor_current_a": current_a,
            "motor_current_limit_a": current_limit_a,
            "motor_load_pct": load_pct,
            "motor_temp_c": temp_c,
            "motor_temp_limit_c": float(max_temp_c),
            "ambient_temp_c": round(ambient_temp_c, 1) if ambient_temp_c is not None else None,
            "pwm_duty_pct": round(float(frame.pwm_pm) / 10.0, 1),
            "estop_closed": estop_closed,
            "pe_clear": pe_clear,
            "fault_latched": fault_latched,
            "motor_enabled": motor_enabled,
            "led_on": led_on,
            "sensors": sensors,
        }
        return self.publish(TOPIC_HMI_TELEMETRY, payload)

    def publish_state(
        self,
        current: SystemState,
        *,
        previous: SystemState | None = None,
        trigger: str | None = None,
        origin: str | None = None,
        reason: str | None = None,
    ) -> bool:
        """Emit ``hmi.state`` matching ``StateChange``."""
        self._fsm_state = current.value
        if self._fsm_state in ("idle", "running", "paused"):
            self._latched_faults.clear()
        payload: dict[str, Any] = {
            "ts": time.time(),
            "previous": previous.value if previous is not None else None,
            "current": current.value,
            "trigger": trigger,
            "origin": origin,
            "reason": reason,
        }
        return self.publish(TOPIC_HMI_STATE, payload)

    def publish_event(
        self,
        *,
        description: str,
        severity: str = "INFO",
        source: str = "system",
        event_id: str | None = None,
        station_id: str | None = None,
        pcb_id: str | None = None,
        reason_code: str | None = None,
        telemetry: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        snapshot: bool = False,
    ) -> bool:
        """Emit ``hmi.event`` matching ``HmiEvent``."""
        if reason_code == "MOTOR_OVERLOAD":
            self._latched_faults.add("motor_driver")
        elif reason_code == "OVERTEMP":
            self._latched_faults.add("temperature_sensor")
        elif reason_code == "SENSOR_LOSS":
            self._latched_faults.update(("current_sensor", "temperature_sensor"))
        sev = severity.upper()
        if sev not in ("INFO", "WARN", "CRITICAL"):
            sev = "INFO"
        body: dict[str, Any] = {
            "event_id": event_id or uuid.uuid4().hex,
            "ts": time.time(),
            "severity": sev,
            "source": source,
            "description": description,
            "station_id": station_id or self._station_id,
            "pcb_id": pcb_id,
            "reason_code": reason_code,
            "telemetry": telemetry,
            "payload": payload,
            "snapshot": snapshot,
        }
        return self.publish(TOPIC_HMI_EVENT, body)

    def publish_voice(
        self,
        *,
        speaker: str,
        text: str,
        intent: str | None = None,
        confidence: float | None = None,
    ) -> bool:
        """Emit ``hmi.voice`` matching ``VoiceEntry``."""
        role = speaker if speaker in ("operator", "assistant", "system") else "system"
        payload: dict[str, Any] = {
            "ts": time.time(),
            "speaker": role,
            "text": text,
            "intent": intent,
            "confidence": confidence,
        }
        return self.publish(TOPIC_HMI_VOICE, payload)

    def publish_voice_status(
        self,
        *,
        mic_active: bool,
        listening: bool,
        noise_floor_dba: float | None = None,
    ) -> bool:
        """Emit ``hmi.voice_status`` matching ``VoiceStatus``."""
        payload: dict[str, Any] = {
            "ts": time.time(),
            "mic_active": mic_active,
            "listening": listening,
            "noise_floor_dba": noise_floor_dba,
        }
        return self.publish(TOPIC_HMI_VOICE_STATUS, payload)

    def publish_inspection(
        self,
        cv: CVFramePayload,
        *,
        event_id: str | None = None,
        pcb_id: str | None = None,
        latency_ms: float | None = None,
        model: str | None = None,
    ) -> bool:
        """Emit ``hmi.inspection`` matching ``InspectionResult``."""
        if cv.jam_suspected:
            verdict = "BOARD_NOT_ALIGNED"
        elif any("missing" in obj.lower() or "defect" in obj.lower() for obj in cv.detected_objects):
            verdict = "FAIL"
        elif cv.confidence < 0.80:
            verdict = "FAIL_REVIEW"
        else:
            verdict = "PASS"

        slots = [
            {
                "slot_id": f"slot_{idx + 1}",
                "label": obj,
                "status": (
                    "missing"
                    if ("missing" in obj.lower() or "defect" in obj.lower())
                    else ("uncertain" if cv.confidence < 0.80 else "present")
                ),
                "confidence": round(cv.confidence, 4),
            }
            for idx, obj in enumerate(cv.detected_objects)
        ]
        payload: dict[str, Any] = {
            "ts": time.time(),
            "pcb_id": pcb_id,
            "verdict": verdict,
            "slots": slots,
            "latency_ms": latency_ms,
            "model": model,
            "event_id": event_id,
        }
        return self.publish(TOPIC_HMI_INSPECTION, payload)

    def publish_frame(self, meta: dict[str, Any], jpeg: bytes) -> bool:
        """Emit 3-part ``hmi.frame`` message."""
        return self.publish_multipart(TOPIC_HMI_FRAME, meta, jpeg)

    def publish_snapshot(self, event_id: str, jpeg: bytes) -> bool:
        """Emit 3-part ``hmi.snapshot`` message."""
        return self.publish_multipart(
            TOPIC_HMI_SNAPSHOT,
            {"event_id": event_id, "ts": time.time()},
            jpeg,
        )

    def _read_cpu_pct(self) -> float | None:
        """Compute incremental host CPU utilisation % from /proc/stat."""
        try:
            first_line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            parts = [int(v) for v in first_line.split()[1:8]]
            idle = parts[3] + parts[4]
            total = sum(parts)
            prev = self._prev_cpu_totals
            self._prev_cpu_totals = (idle, total)
            if prev is None:
                return None
            delta_total = total - prev[1]
            delta_idle = idle - prev[0]
            if delta_total <= 0:
                return None
            return round(max(0.0, min(100.0, (1.0 - delta_idle / delta_total) * 100.0)), 1)
        except (OSError, IndexError, ValueError):
            return None

    def publish_diagnostics(
        self,
        health: BridgeHealth,
        telemetry: TelemetryFrame | None,
        *,
        settings: OrchestratorSettings,
        slm_state: str | None = None,
        tts_enabled: bool = True,
        uptime_s: float = 0.0,
    ) -> bool:
        """Emit ``hmi.diagnostics`` matching ``DiagnosticsSnapshot`` (~1 Hz)."""
        ram_used_mb, ram_total_mb = _read_linux_mem_mb()
        storage_used_gb, storage_total_gb = _read_disk_gb()
        cpu_pct = self._read_cpu_pct()
        host_temp_c = _read_linux_temp_c()

        slm_status_map = {
            "UP": "running",
            "DEGRADED": "degraded",
            "DOWN": "stopped",
            "DISABLED": "disabled",
        }
        slm_container_status = slm_status_map.get((slm_state or "DISABLED").upper(), "disabled")

        containers = [
            {
                "name": "orchestrator",
                "status": "running",
                "uptime_s": round(uptime_s, 1),
            },
            {
                "name": "tts-piper",
                "status": "running" if tts_enabled else "disabled",
                "uptime_s": round(uptime_s, 1),
            },
            {
                "name": "slm-llama",
                "status": slm_container_status,
                "uptime_s": round(uptime_s, 1) if slm_container_status == "running" else None,
            },
        ]

        now_mono = time.monotonic()
        hb_age_ms = (
            round(max(0.0, (now_mono - health.last_valid_frame_at) * 1000.0), 1)
            if health.last_valid_frame_at is not None
            else None
        )
        dropped = health.bad_crc + health.bad_magic + health.out_of_seq + health.duplicate_frames
        frames_total = health.telemetry_frames_rx + dropped

        transport_label = (
            "Mock MCU Transport"
            if settings.transport_profile == "mock"
            else f"Arduino Bridge ({settings.transport_profile})"
        )

        mcu_io: list[dict[str, Any]] = []
        if telemetry is not None:
            flags = telemetry.flags
            estop_closed = bool(flags & _FLAG_ESTOP_CLOSED)
            pe_clear = bool(flags & _FLAG_PE_CLEAR)
            motor_en = bool(flags & _FLAG_MOTOR_ENABLED)
            mcu_io = [
                {
                    "port": "DI-0",
                    "function": "Hardware E-Stop",
                    "value": "CLOSED" if estop_closed else "OPEN",
                    "state": "ok" if estop_closed else "fault",
                },
                {
                    "port": "DI-1",
                    "function": "Photoelectric Beam",
                    "value": "CLEAR" if pe_clear else "BLOCKED",
                    "state": "ok" if pe_clear else "warn",
                },
                {
                    "port": "PWM-0",
                    "function": "Belt Motor Drive",
                    "value": f"{telemetry.pwm_pm / 10.0:.1f}%",
                    "state": "ok" if motor_en else "idle",
                },
                {
                    "port": "ADC-0",
                    "function": "Motor Current",
                    "value": f"{telemetry.current_ma / 1000.0:.2f} A",
                    "state": (
                        "warn"
                        if telemetry.current_ma >= settings.max_current_ma * 0.85
                        else "ok"
                    ),
                },
            ]

        payload: dict[str, Any] = {
            "ts": time.time(),
            "host": {
                "model": "Qualcomm QRB2210",
                "cpu_pct": cpu_pct,
                "ram_used_mb": ram_used_mb,
                "ram_total_mb": ram_total_mb,
                "storage_used_gb": storage_used_gb,
                "storage_total_gb": storage_total_gb,
                "temp_c": host_temp_c,
                "containers": containers,
            },
            "bridge": {
                "transport": transport_label,
                "link_state": health.link_state.value,
                "baud": settings.uart_baud,
                "heartbeat_period_ms": round(settings.heartbeat_interval_s * 1000.0, 1),
                "heartbeat_age_ms": hb_age_ms,
                "command_ttl_ms": float(settings.default_ttl_ms),
                "link_loss_timeout_ms": float(settings.lost_threshold_ms),
                "frames_total": frames_total,
                "crc_pass": health.telemetry_frames_rx,
                "dropped": dropped,
            },
            "mcu": {
                "model": "STM32U585",
                "io": mcu_io,
                "power": [
                    {"name": "MPU Core", "nominal_v": 1.8, "measured_v": 1.8},
                    {"name": "MCU Core", "nominal_v": 3.3, "measured_v": 3.3},
                    {"name": "Motor Power", "nominal_v": 24.0, "measured_v": 24.0},
                ],
            },
        }
        return self.publish(TOPIC_HMI_DIAGNOSTICS, payload)


__all__ = ["HmiPublisher"]
