"""mcu_sim.py — Standalone simulated STM32U585 MCU + conveyor plant physics.

Speaks the B-03 v1.1 binary protocol over any ``ByteTransport`` (e.g., COBS-framed
``PipeTransport`` on a Unix domain socket or ``MockMcuTransport`` in unit tests).
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import struct
import sys
import time
from pathlib import Path
from typing import Final

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ORCH_DIR = str(_REPO_ROOT / "orchestrator")
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)

from bridge import codec
from bridge.transport import ByteTransport
from schemas.arbiter import ReasonCode
from schemas.bridge import McuEventKind, McuState

FLAG_ESTOP_CLOSED: Final[int] = 1 << 0
FLAG_PE_CLEAR: Final[int] = 1 << 1
FLAG_HB_VALID: Final[int] = 1 << 2
FLAG_FAULT_LATCHED: Final[int] = 1 << 3
FLAG_MOTOR_ENABLED: Final[int] = 1 << 4
FLAG_SENSORS_OK: Final[int] = 1 << 5
FLAG_ENCODER_OK: Final[int] = 1 << 6
FLAG_VOICE_ACTIVE: Final[int] = 1 << 6
FLAG_LED_ON: Final[int] = 1 << 7


class SimulatedMcu:
    """Simulates the STM32U585 MCU and conveyor electromechanical dynamics."""

    def __init__(
        self,
        transport: ByteTransport,
        *,
        boot_id: int = 0x1234,
        fw_ver: int = 0x0100,
        realistic_physics: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        self._transport = transport
        self._boot_id = boot_id
        self._fw_ver = fw_ver
        self._realistic_physics = realistic_physics
        self._logger = logger or logging.getLogger("eaa.sim.mcu")

        self._running = False
        self._tasks: list[asyncio.Task[None]] = []

        # Internal state
        self._mcu_state = McuState.STOPPED
        self._fault_reason = 0
        self._setpoint_mms = 100
        self._actual_speed_mms = 0.0
        self._current_ma = 850 if not realistic_physics else 180
        self._ambient_temp_c = 26.5
        self._temp_c10 = 342 if not realistic_physics else 268  # 26.8 °C ambient
        self._flags = (
            FLAG_ESTOP_CLOSED
            | FLAG_PE_CLEAR
            | FLAG_HB_VALID
            | FLAG_SENSORS_OK
            | FLAG_ENCODER_OK
            | FLAG_LED_ON
        )

        # Sequence and timing
        self._seq = 0
        self._last_rx_seq = 0
        self._start_time = time.monotonic()
        self._last_heartbeat_at = time.monotonic()
        self._watchdog_enabled = True

        # Event retransmission
        self._event_seq = 0
        self._pending_events: dict[int, bytes] = {}

    @property
    def mcu_state(self) -> McuState:
        return self._mcu_state

    @property
    def setpoint_mms(self) -> int:
        return self._setpoint_mms

    @property
    def current_ma(self) -> int:
        return self._current_ma

    @property
    def ambient_temp_c(self) -> float:
        return self._ambient_temp_c

    @property
    def temp_c10(self) -> int:
        return self._temp_c10

    @property
    def actual_speed_mms(self) -> float:
        return self._actual_speed_mms

    @property
    def flags(self) -> int:
        return self._flags

    def _tick_ms(self) -> int:
        return int((time.monotonic() - self._start_time) * 1000) & 0xFFFFFFFF

    def _next_seq(self) -> int:
        s = self._seq
        self._seq = (self._seq + 1) & 0xFFFF
        return s

    async def start(self) -> None:
        """Start the SimulatedMcu processing loops."""
        if self._running:
            return
        self._running = True
        self._start_time = time.monotonic()
        self._last_heartbeat_at = time.monotonic()

        self._tasks = [
            asyncio.create_task(self._rx_loop(), name="sim-mcu-rx"),
            asyncio.create_task(self._telemetry_loop(), name="sim-mcu-telem"),
            asyncio.create_task(self._watchdog_loop(), name="sim-mcu-watchdog"),
        ]

    async def stop(self) -> None:
        """Stop the SimulatedMcu gracefully."""
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # ------------------------------------------------------------------
    # Fault injection methods
    # ------------------------------------------------------------------

    def inject_estop(self) -> None:
        """Simulate hardware emergency stop activation (behaves like UI stop with origin='mcu')."""
        self._flags &= ~FLAG_MOTOR_ENABLED
        self._target_speed_mms = 0
        self._mcu_state = McuState.STOPPED
        self.emit_event(
            McuEventKind.HARDWARE_ESTOP,
            reason=ReasonCode.ERR_ESTOP_ACTIVE,
            observed=0,
            threshold=1,
        )

    def inject_jam(self) -> None:
        """Simulate jam detected by photoelectric beam."""
        self._mcu_state = McuState.STOPPED
        self._setpoint_mms = 0
        self._current_ma = 0
        self._flags &= ~(FLAG_PE_CLEAR | FLAG_MOTOR_ENABLED)
        self.emit_event(
            McuEventKind.JAM_DETECTED,
            reason=ReasonCode.ERR_PHOTOELECTRIC_BLOCKED,
            observed=1,
            threshold=0,
        )

    def set_motor_driver(self, jam: bool) -> None:
        """Toggle motor driver fault/normal."""
        if jam:
            self._flags |= FLAG_FAULT_LATCHED
            self._flags &= ~FLAG_MOTOR_ENABLED
            self._mcu_state = McuState.SAFE_STOP
            self._setpoint_mms = 0
            self._fault_reason = ReasonCode.ERR_MOTOR_OVERCURRENT
            self.emit_event(
                McuEventKind.MOTOR_OVERLOAD,
                reason=ReasonCode.ERR_MOTOR_OVERCURRENT,
                observed=self._current_ma,
                threshold=2500,
            )
        else:
            self._flags &= ~FLAG_FAULT_LATCHED
            if self._mcu_state == McuState.SAFE_STOP:
                self._mcu_state = McuState.STOPPED
            self._fault_reason = ReasonCode.OK_NOMINAL

    def set_rotary_encoder(self, jam: bool) -> None:
        """Toggle rotary encoder fault/normal."""
        if jam:
            self._flags &= ~FLAG_ENCODER_OK
            self.emit_event(
                McuEventKind.SENSOR_LOSS,
                reason=ReasonCode.ERR_SENSOR_LOSS,
                observed=0,
                threshold=1,
            )
        else:
            self._flags |= FLAG_ENCODER_OK

    def set_current_sensor(self, jam: bool) -> None:
        """Toggle current sensor fault/normal."""
        if jam:
            self._flags &= ~FLAG_SENSORS_OK
            self.emit_event(
                McuEventKind.SENSOR_LOSS,
                reason=ReasonCode.ERR_SENSOR_LOSS,
                observed=0,
                threshold=1,
            )
        else:
            self._flags |= FLAG_SENSORS_OK

    def set_temp_sensor(self, jam: bool) -> None:
        """Toggle temperature sensor fault/normal."""
        if jam:
            self._temp_c10 = 32766
            self.emit_event(
                McuEventKind.SENSOR_LOSS,
                reason=ReasonCode.ERR_SENSOR_LOSS,
                observed=32766,
                threshold=800,
            )
        else:
            self._temp_c10 = int(round(self._ambient_temp_c * 10))

    def inject_overcurrent(self, current_ma: int = 3000) -> None:
        """Simulate motor overcurrent."""
        self._current_ma = current_ma
        if current_ma > 2500:
            self._mcu_state = McuState.SAFE_STOP
            self._fault_reason = ReasonCode.ERR_MOTOR_OVERCURRENT
            self._flags |= FLAG_FAULT_LATCHED
            self._flags &= ~FLAG_MOTOR_ENABLED
            self.emit_event(
                McuEventKind.MOTOR_OVERLOAD,
                reason=ReasonCode.ERR_MOTOR_OVERCURRENT,
                observed=current_ma,
                threshold=2500,
            )

    def restore(self) -> None:
        """Restore all sensor flags to healthy status."""
        self._flags = (
            FLAG_ESTOP_CLOSED
            | FLAG_PE_CLEAR
            | FLAG_HB_VALID
            | FLAG_SENSORS_OK
            | FLAG_ENCODER_OK
            | FLAG_LED_ON
        )
        self._current_ma = 850 if not self._realistic_physics else 180
        self._fault_reason = 0
        self._last_heartbeat_at = time.monotonic()

    def clear_jam(self) -> None:
        """Clear photoelectric beam blockage."""
        self._flags |= FLAG_PE_CLEAR

    def set_temp_c(self, temp_c: float) -> None:
        """Override motor temperature in °C."""
        self._temp_c10 = int(round(temp_c * 10.0))
        self._temp_base_c10 = float(self._temp_c10)
        self._temp_override = True
        if temp_c >= 80.0:
            self._mcu_state = McuState.SAFE_STOP
            self._setpoint_mms = 0
            self._current_ma = 0
            self._flags &= ~FLAG_MOTOR_ENABLED
            self._flags |= FLAG_FAULT_LATCHED
            self._fault_reason = ReasonCode.ERR_MOTOR_OVERTEMP
            self.emit_event(
                McuEventKind.OVERTEMP,
                reason=ReasonCode.ERR_MOTOR_OVERTEMP,
                observed=self._temp_c10,
                threshold=800,
            )

    def set_ambient_temp_c(self, temp_c: float) -> None:
        """Override ambient temperature in °C."""
        self._ambient_temp_c = float(temp_c)

    def set_led(self, on: bool) -> None:
        """Toggle the inspection LED ring flag."""
        if on:
            self._flags |= FLAG_LED_ON
        else:
            self._flags &= ~FLAG_LED_ON

    def emit_event(
        self,
        event_kind: McuEventKind,
        reason: int = 0,
        observed: int = 0,
        threshold: int = 0,
    ) -> None:
        """Queue and transmit an unsolicited MCU event."""
        self._event_seq = (self._event_seq + 1) & 0xFFFF
        payload = struct.pack(
            "<BBHBhh",
            int(event_kind),
            reason,
            self._event_seq,
            int(self._mcu_state),
            observed,
            threshold,
        )
        frame = codec.encode_frame(
            msg_type=codec.MT_MCU_EVENT,
            seq=self._next_seq(),
            ack=self._last_rx_seq,
            tick_ms=self._tick_ms(),
            flags=self._flags,
            payload=payload,
        )
        self._pending_events[self._event_seq] = frame
        asyncio.create_task(self._send_raw(frame))

    def emit_voice_event(
        self,
        kind: int,
        confidence_pct: int = 95,
        model_ver: int = 0x0100,
    ) -> None:
        """Queue and transmit a VOICE_EVENT frame (0x93)."""
        if kind == 1:
            self._mcu_state = McuState.STOPPED
            self._flags &= ~FLAG_MOTOR_ENABLED
            self._flags &= ~FLAG_VOICE_ACTIVE
        elif kind == 0:
            self._flags |= FLAG_VOICE_ACTIVE

        self._event_seq = (self._event_seq + 1) & 0xFFFF
        frame = codec.encode_voice_event(
            seq=self._next_seq(),
            ack=self._last_rx_seq,
            tick_ms=self._tick_ms(),
            flags=self._flags,
            kind=kind,
            confidence_pct=confidence_pct,
            event_seq=self._event_seq,
            mcu_state=int(self._mcu_state),
            model_ver=model_ver,
        )
        self._pending_events[self._event_seq] = frame
        asyncio.create_task(self._send_raw(frame))

    # ------------------------------------------------------------------
    # Frame reception loop
    # ------------------------------------------------------------------

    async def _send_raw(self, frame: bytes) -> None:
        try:
            await self._transport.send(frame)
        except Exception:
            if self._running:
                self._logger.debug("SimulatedMcu failed to send frame", exc_info=True)

    async def _rx_loop(self) -> None:
        while self._running:
            try:
                data = await self._transport.recv()
            except asyncio.CancelledError:
                break
            except Exception:
                if not self._running:
                    break
                self._logger.debug("SimulatedMcu recv ended/retrying", exc_info=True)
                await asyncio.sleep(0.05)
                continue

            dec = codec.decode_frame(data)
            if dec is None:
                continue

            msg_type, seq, ack, tick_ms, flags, payload = dec
            self._last_rx_seq = seq
            await self._handle_frame(msg_type, seq, payload)

    async def _handle_frame(self, msg_type: int, seq: int, payload: bytes) -> None:
        if msg_type == codec.MT_HELLO:
            ack_payload = struct.pack(
                "<BHHBB",
                codec.PROTO_VER,
                self._boot_id & 0xFFFF,
                self._fw_ver,
                int(self._mcu_state),
                self._fault_reason,
            )
            ack_frame = codec.encode_frame(
                msg_type=codec.MT_HELLO_ACK,
                seq=self._next_seq(),
                ack=self._last_rx_seq,
                tick_ms=self._tick_ms(),
                flags=self._flags,
                payload=ack_payload,
            )
            await self._send_raw(ack_frame)

        elif msg_type == codec.MT_HEARTBEAT:
            self._last_heartbeat_at = time.monotonic()
            self._flags |= FLAG_HB_VALID

        elif msg_type == codec.MT_EVENT_ACK:
            if len(payload) >= 2:
                event_seq = struct.unpack_from("<H", payload)[0]
                self._pending_events.pop(event_seq, None)

        elif msg_type == codec.MT_RUN:
            cmd_id, ttl_ms, kind, setpoint_mms = struct.unpack_from("<HHBH", payload)
            if self._mcu_state in (McuState.STOPPED, McuState.RUNNING):
                self._mcu_state = McuState.RUNNING
                self._setpoint_mms = setpoint_mms
                self._flags |= FLAG_MOTOR_ENABLED
                result = 0
                reason = ReasonCode.OK_NOMINAL
            else:
                result = 1
                reason = ReasonCode.ERR_STATE_NOT_PERMITTED
            await self._send_cmd_ack(cmd_id, result, reason)

        elif msg_type == codec.MT_SET_SPEED:
            cmd_id, ttl_ms, setpoint_mms = struct.unpack_from("<HHH", payload)
            self._setpoint_mms = setpoint_mms
            await self._send_cmd_ack(cmd_id, 0, ReasonCode.OK_NOMINAL)

        elif msg_type == codec.MT_STOP:
            cmd_id, ttl_ms, kind = struct.unpack_from("<HHB", payload)
            self._mcu_state = McuState.STOPPED
            self._flags &= ~FLAG_MOTOR_ENABLED
            await self._send_cmd_ack(cmd_id, 0, ReasonCode.OK_NOMINAL)

        elif msg_type == codec.MT_HALT:
            cmd_id, ttl_ms = struct.unpack_from("<HH", payload)
            self._mcu_state = McuState.SAFE_STOP
            self._fault_reason = ReasonCode.ERR_MPU_HALT_REQUEST
            self._flags |= FLAG_FAULT_LATCHED
            self._flags &= ~FLAG_MOTOR_ENABLED
            await self._send_cmd_ack(cmd_id, 0, ReasonCode.OK_NOMINAL)

        elif msg_type == codec.MT_CLEAR_FAULT:
            cmd_id, ttl_ms = struct.unpack_from("<HH", payload)
            if self._mcu_state == McuState.SAFE_STOP:
                self._mcu_state = McuState.STOPPED
                self._fault_reason = 0
                self._flags &= ~FLAG_FAULT_LATCHED
            await self._send_cmd_ack(cmd_id, 0, ReasonCode.OK_NOMINAL)

    async def _send_cmd_ack(self, cmd_id: int, result: int, reason: int) -> None:
        payload = struct.pack("<HBBB", cmd_id, result, reason, int(self._mcu_state))
        frame = codec.encode_frame(
            msg_type=codec.MT_CMD_ACK,
            seq=self._next_seq(),
            ack=self._last_rx_seq,
            tick_ms=self._tick_ms(),
            flags=self._flags,
            payload=payload,
        )
        await self._send_raw(frame)

    # ------------------------------------------------------------------
    # Telemetry and Watchdog loops
    # ------------------------------------------------------------------

    def _step_physics(self, elapsed_s: float) -> tuple[int, int, int, int]:
        """Compute (speed_mms, current_ma, temp_c10, pwm_pm) for this 50ms tick."""
        if not self._realistic_physics:
            speed = self._setpoint_mms if self._mcu_state == McuState.RUNNING else 0
            pwm = self._setpoint_mms if self._mcu_state == McuState.RUNNING else 0
            return speed, self._current_ma, self._temp_c10, pwm

        is_running = self._mcu_state == McuState.RUNNING
        target_speed = float(self._setpoint_mms) if is_running else 0.0

        # Smooth belt ramp (accelerates/decelerates toward target)
        alpha = 0.20 if is_running else 0.30
        self._actual_speed_mms += (target_speed - self._actual_speed_mms) * alpha
        if not is_running and self._actual_speed_mms < 0.8:
            self._actual_speed_mms = 0.0

        ripple = random.uniform(-1.5, 1.5) if self._actual_speed_mms > 2.0 else 0.0
        speed_out = max(0, int(round(self._actual_speed_mms + ripple)))

        # Motor current: ~180 mA idle standby; ~650-1350 mA scaled by speed + mechanical ripple
        if is_running:
            base_ma = 620.0 + (self._actual_speed_mms * 1.45)
            load_wave = 35.0 * math.sin(elapsed_s * 1.8) + random.uniform(-18.0, 18.0)
            self._current_ma = max(200, int(round(base_ma + load_wave)))
            pwm = min(1000, max(100, int(round(self._actual_speed_mms * 2.0))))
        else:
            self._current_ma = 0
            pwm = 0

        # Gradual thermal curve: warms toward ~39.5 °C under load, cools toward ambient when idle
        self._ambient_temp_c = 26.5 + 0.3 * math.sin(elapsed_s * 0.05)
        if self._temp_c10 in (32766, 32767):
            pass
        elif not getattr(self, "_temp_override", False):
            ambient_c10 = self._ambient_temp_c * 10.0
            target_temp_c10 = ambient_c10 + (self._current_ma / 1000.0) * 115.0 if is_running else ambient_c10
            current_temp_c10 = float(self._temp_c10)
            current_temp_c10 += (target_temp_c10 - current_temp_c10) * 0.008
            self._temp_c10 = int(round(current_temp_c10))
        else:
            jitter = 2.0 * math.sin(elapsed_s * 0.7) + random.uniform(-1.0, 1.0)
            self._temp_c10 = int(round(self._temp_base_c10 + jitter))

        return speed_out, self._current_ma, self._temp_c10, pwm

    async def _telemetry_loop(self) -> None:
        """Transmit 20 Hz (50 ms period) TELEMETRY frames."""
        t0 = time.monotonic()
        while self._running:
            speed, current_ma, temp_c10, pwm = self._step_physics(time.monotonic() - t0)
            payload = struct.pack(
                "<BBHHHhBH",
                int(self._mcu_state),
                self._fault_reason,
                self._setpoint_mms,
                speed,
                current_ma,
                temp_c10,
                0x00,
                pwm,
            )
            frame = codec.encode_frame(
                msg_type=codec.MT_TELEMETRY,
                seq=self._next_seq(),
                ack=self._last_rx_seq,
                tick_ms=self._tick_ms(),
                flags=self._flags,
                payload=payload,
            )
            await self._send_raw(frame)
            await asyncio.sleep(0.05)

    async def _watchdog_loop(self) -> None:
        """MCU-side heartbeat watchdog (300 ms timeout)."""
        while self._running:
            await asyncio.sleep(0.05)
            if not self._watchdog_enabled:
                continue

            elapsed = time.monotonic() - self._last_heartbeat_at
            if elapsed > 0.300 and self._mcu_state == McuState.RUNNING:
                self._flags &= ~FLAG_HB_VALID
                self._flags &= ~FLAG_MOTOR_ENABLED
                self._flags |= FLAG_FAULT_LATCHED
                self._mcu_state = McuState.SAFE_STOP
                self._fault_reason = ReasonCode.ERR_HEARTBEAT_TIMEOUT
                self.emit_event(
                    McuEventKind.HEARTBEAT_TIMEOUT,
                    reason=ReasonCode.ERR_HEARTBEAT_TIMEOUT,
                    observed=int(elapsed * 1000),
                    threshold=300,
                )
