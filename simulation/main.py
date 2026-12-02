"""main.py — Standalone realtime hardware & inspection simulation daemon.

Runs as a separate OS process from ``orchestrator``:
1. Serves the B-03 v1.1 ``SimulatedMcu`` over a COBS-framed Unix domain socket
   (``<EAA_IPC_DIR>/mcu.sock``) with realistic belt speed ramps, motor current,
   and thermal curves.
2. Publishes realistic ``cv.frame`` PCB inspection events on ``cv.pub`` while
   the belt is running so the HMI Inspection panel and Event Logs update live.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import signal
import sys
import time
from pathlib import Path

import zmq

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ORCH_DIR = str(_REPO_ROOT / "orchestrator")
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bridge.transport import PipeTransport
from constants.zmq_topics import RouterEndpoints, default_ipc_dir
from config import OrchestratorSettings
from schemas.bridge import McuState
from simulation.mcu_sim import SimulatedMcu

LOGGER = logging.getLogger("eaa.simulation")


class SimulationDaemon:
    """Hosts the Unix-socket SimulatedMcu server and periodic CV inspection publisher."""

    def __init__(self, ipc_dir: Path, *, cv_interval_s: float = 4.0) -> None:
        self._ipc_dir = ipc_dir
        self._socket_path = ipc_dir / "mcu.sock"
        control_settings = OrchestratorSettings.from_env()
        self._mcu_host = control_settings.tcp_host
        self._mcu_port = control_settings.tcp_port
        self._mcu_endpoint = (
            f"tcp://{self._mcu_host}:{self._mcu_port}"
            if os.name == "nt"
            else str(self._socket_path)
        )
        endpoints = RouterEndpoints.default(None if os.name == "nt" else ipc_dir)
        self._cv_endpoint = endpoints.cv_sub
        self._sensor_endpoint = endpoints.sensor_sub
        self._cv_interval_s = cv_interval_s

        self._server: asyncio.AbstractServer | None = None
        self._active_mcu: SimulatedMcu | None = None
        self._zmq_ctx: zmq.Context | None = None
        self._cv_pub: zmq.Socket | None = None
        self._sensor_pub: zmq.Socket | None = None
        self._cv_task: asyncio.Task[None] | None = None
        self._sensor_task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        self._ipc_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt" and self._socket_path.exists():
            self._socket_path.unlink()

        self._zmq_ctx = zmq.Context()
        cv_pub = self._zmq_ctx.socket(zmq.PUB)
        cv_pub.setsockopt(zmq.SNDHWM, 20)
        cv_pub.setsockopt(zmq.LINGER, 0)
        cv_pub.bind(self._cv_endpoint)
        self._cv_pub = cv_pub

        sensor_pub = self._zmq_ctx.socket(zmq.PUB)
        sensor_pub.setsockopt(zmq.SNDHWM, 20)
        sensor_pub.setsockopt(zmq.LINGER, 0)
        sensor_pub.bind(self._sensor_endpoint)
        self._sensor_pub = sensor_pub

        self._running = True
        if os.name == "nt":
            self._server = await asyncio.start_server(
                self._handle_client,
                host=self._mcu_host,
                port=self._mcu_port,
            )
        else:
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                path=str(self._socket_path),
            )
        self._cv_task = asyncio.create_task(self._cv_loop(), name="sim-cv-loop")
        self._sensor_task = asyncio.create_task(self._sensor_loop(), name="sim-sensor-loop")
        LOGGER.info(
            "SimulationDaemon listening: mcu=%s cv=%s sensor=%s",
            self._mcu_endpoint,
            self._cv_endpoint,
            self._sensor_endpoint,
        )

    async def stop(self) -> None:
        self._running = False
        for task in (self._cv_task, self._sensor_task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._cv_task = None
        self._sensor_task = None
        if self._active_mcu is not None:
            await self._active_mcu.stop()
            self._active_mcu = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if os.name != "nt" and self._socket_path.exists():
            try:
                self._socket_path.unlink()
            except OSError:
                pass
        if self._cv_pub is not None:
            self._cv_pub.close(linger=0)
            self._cv_pub = None
        if self._sensor_pub is not None:
            self._sensor_pub.close(linger=0)
            self._sensor_pub = None
        if self._zmq_ctx is not None:
            self._zmq_ctx.term()
            self._zmq_ctx = None
        LOGGER.info("SimulationDaemon stopped")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        LOGGER.info("Orchestrator connected to simulated MCU endpoint %s", self._mcu_endpoint)
        if self._active_mcu is not None:
            await self._active_mcu.stop()

        transport = PipeTransport(reader, writer)
        mcu = SimulatedMcu(transport, realistic_physics=True)
        self._active_mcu = mcu
        await mcu.start()
        try:
            while self._running and not writer.is_closing():
                await asyncio.sleep(0.25)
        finally:
            await mcu.stop()
            if self._active_mcu is mcu:
                self._active_mcu = None
            await transport.close()
            LOGGER.info("Orchestrator disconnected from simulated MCU socket")

    async def _cv_loop(self) -> None:
        """Emit realistic PCB inspection frames while the simulated conveyor is running."""
        while self._running:
            await asyncio.sleep(self._cv_interval_s)
            mcu = self._active_mcu
            if mcu is None or mcu.mcu_state != McuState.RUNNING or self._cv_pub is None:
                continue

            roll = random.random()
            if roll < 0.80:
                objects = ["pcb_board", "u1_ic_ok", "c4_cap_ok", "j2_header_ok"]
                conf = round(random.uniform(0.91, 0.99), 3)
            elif roll < 0.94:
                objects = ["pcb_board", "u1_ic_ok", "c4_cap_uncertain"]
                conf = round(random.uniform(0.71, 0.79), 3)
            else:
                objects = ["pcb_board", "u1_ic_ok", "c4_cap_missing"]
                conf = round(random.uniform(0.88, 0.96), 3)

            payload = {
                "timestamp": time.time(),
                "camera_id": "cam0",
                "detected_objects": objects,
                "confidence": conf,
                "jam_suspected": False,
            }
            try:
                self._cv_pub.send_multipart(
                    [b"cv.frame", json.dumps(payload).encode("utf-8")],
                    flags=zmq.NOBLOCK,
                )
            except zmq.Again:
                pass

    def emit_cv(self, kind: str = "pass") -> None:
        """Emit an immediate cv.frame inspection event (pass|fail|review|jam)."""
        if self._cv_pub is None:
            return
        k = kind.lower()
        jam = k == "jam"
        if k == "fail":
            objects = ["pcb_board", "u1_ic_ok", "c4_cap_missing"]
            conf = 0.93
        elif k == "review":
            objects = ["pcb_board", "u1_ic_ok", "c4_cap_uncertain"]
            conf = 0.74
        elif jam:
            objects = ["pcb_board", "jam_obstruction"]
            conf = 0.96
        else:
            objects = ["pcb_board", "u1_ic_ok", "c4_cap_ok", "j2_header_ok"]
            conf = 0.97

        payload = {
            "timestamp": time.time(),
            "camera_id": "cam0",
            "detected_objects": objects,
            "confidence": conf,
            "jam_suspected": jam,
        }
        try:
            self._cv_pub.send_multipart(
                [b"cv.frame", json.dumps(payload).encode("utf-8")],
                flags=zmq.NOBLOCK,
            )
        except zmq.Again:
            pass

    @property
    def active_mcu(self) -> SimulatedMcu | None:
        return self._active_mcu

    async def _sensor_loop(self) -> None:
        """Emit 1 Hz sensor.snapshot with ambient temperature from SimulatedMcu."""
        while self._running:
            await asyncio.sleep(1.0)
            mcu = self._active_mcu
            if mcu is None or self._sensor_pub is None:
                continue
            flags = mcu.flags
            payload = {
                "timestamp_ms": int(time.time() * 1000),
                "motor_current_amp": round(mcu.current_ma / 1000.0, 3),
                "infrared_temp_celsius": round(mcu.temp_c10 / 10.0, 1),
                "conveyor_speed_mms": round(mcu.actual_speed_mms, 1),
                "optical_curtain_clear": bool(flags & (1 << 1)),
                "estop_circuit_closed": bool(flags & (1 << 0)),
                "ambient_temp_c": round(mcu.ambient_temp_c, 1),
            }
            try:
                self._sensor_pub.send_multipart(
                    [b"sensor.snapshot", json.dumps(payload).encode("utf-8")],
                    flags=zmq.NOBLOCK,
                )
            except zmq.Again:
                pass

    def emit_cv(self, kind: str = "pass") -> None:
        """Emit an immediate cv.frame inspection event (pass|fail|review|jam)."""
        if self._cv_pub is None:
            return
        k = kind.lower()
        jam = k == "jam"
        if k == "fail":
            objects = ["pcb_board", "u1_ic_ok", "c4_cap_missing"]
            conf = 0.93
        elif k == "review":
            objects = ["pcb_board", "u1_ic_ok", "c4_cap_uncertain"]
            conf = 0.74
        elif jam:
            objects = ["pcb_board", "jam_obstruction"]
            conf = 0.96
        else:
            objects = ["pcb_board", "u1_ic_ok", "c4_cap_ok", "j2_header_ok"]
            conf = 0.97

        payload = {
            "timestamp": time.time(),
            "camera_id": "cam0",
            "detected_objects": objects,
            "confidence": conf,
            "jam_suspected": jam,
        }
        try:
            self._cv_pub.send_multipart(
                [b"cv.frame", json.dumps(payload).encode("utf-8")],
                flags=zmq.NOBLOCK,
            )
        except zmq.Again:
            pass

    @property
    def active_mcu(self) -> SimulatedMcu | None:
        return self._active_mcu


_HELP_TEXT = """
Simulation CLI commands:
  status                 Show current MCU state, speed, current, temp, flags
  estop                  Trigger hardware E-stop (SAFE_STOP)
  jam                    Block photoelectric beam (JAM_DETECTED)
  clearjam               Clear photoelectric beam
  overcurrent [mA]       Inject motor overcurrent (default: 3000 mA)
  temp <C>               Set motor temperature in °C (e.g. temp 85)
  ambient <C>            Set ambient temperature in °C (e.g. ambient 32)
  led <on|off>           Toggle inspection LED ring
  motor <normal|jam>     Set motor driver normal or fault/jam
  encoder <normal|jam>   Set rotary encoder normal or fault/jam
  pe <normal|jam>        Set photoelectric sensor normal or jam
  current <normal|jam>   Set current sensor normal or fault/jam
  tempsensor <normal|jam> Set temperature sensor normal or fault/jam
  restore                Restore all healthy sensor flags
  help                   Show this help
  quit                   Stop simulation daemon
""".strip()


_cli_active = False


class _PromptSafeHandler(logging.StreamHandler):
    """StreamHandler that preserves the interactive ``sim> `` prompt."""

    def emit(self, record: logging.LogRecord) -> None:
        if _cli_active:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
        super().emit(record)
        if _cli_active:
            sys.stdout.write("sim> ")
            sys.stdout.flush()


async def _interactive_cli(daemon: SimulationDaemon, stop_event: asyncio.Event) -> None:
    global _cli_active
    if not sys.stdin.isatty():
        return
    print("\n" + _HELP_TEXT + "\n", flush=True)
    _cli_active = True
    loop = asyncio.get_running_loop()
    while not stop_event.is_set():
        try:
            def _read_line() -> str:
                sys.stdout.write("sim> ")
                sys.stdout.flush()
                return sys.stdin.readline()

            line = await loop.run_in_executor(None, _read_line)
            if not line:
                break
        except (EOFError, KeyboardInterrupt):
            stop_event.set()
            break
        parts = line.strip().split()
        if not parts:
            continue
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        mcu = daemon.active_mcu

        if cmd in ("help", "?"):
            print(_HELP_TEXT)
        elif cmd in ("quit", "exit"):
            stop_event.set()
            break
        elif mcu is None:
            print("No orchestrator connected to mcu.sock yet.")
        elif cmd == "status":
            print(
                f"state={mcu.mcu_state.name} setpoint={mcu.setpoint_mms}mm/s "
                f"speed={mcu.actual_speed_mms:.1f}mm/s current={mcu.current_ma}mA "
                f"temp={mcu.temp_c10 / 10.0:.1f}C ambient={mcu.ambient_temp_c:.1f}C "
                f"flags=0x{mcu.flags:02X}"
            )
        elif cmd == "estop":
            mcu.inject_estop()
            print("Injected HARDWARE_ESTOP")
        elif cmd == "jam":
            mcu.inject_jam()
            print("Injected JAM_DETECTED (PE blocked)")
        elif cmd == "clearjam":
            mcu.clear_jam()
            print("Cleared PE beam")
        elif cmd == "motor" and arg in ("normal", "jam"):
            mcu.set_motor_driver(arg == "jam")
            print(f"Motor driver set to {arg}")
        elif cmd == "encoder" and arg in ("normal", "jam"):
            mcu.set_rotary_encoder(arg == "jam")
            print(f"Rotary encoder set to {arg}")
        elif cmd == "pe" and arg in ("normal", "jam"):
            if arg == "jam":
                mcu.inject_jam()
            else:
                mcu.clear_jam()
            print(f"Photoelectric sensor set to {arg}")
        elif cmd == "current" and arg in ("normal", "jam"):
            mcu.set_current_sensor(arg == "jam")
            print(f"Current sensor set to {arg}")
        elif cmd == "tempsensor" and arg in ("normal", "jam"):
            mcu.set_temp_sensor(arg == "jam")
            print(f"Temperature sensor set to {arg}")
        elif cmd == "overcurrent":
            ma = int(arg) if arg else 3000
            mcu.inject_overcurrent(ma)
            print(f"Injected overcurrent ({ma} mA)")
        elif cmd == "temp" and arg:
            mcu.set_temp_c(float(arg))
            print(f"Set motor temp to {float(arg):.1f} °C")
        elif cmd == "ambient" and arg:
            mcu.set_ambient_temp_c(float(arg))
            print(f"Set ambient temp to {float(arg):.1f} °C")
        elif cmd == "led" and arg.lower() in ("on", "off"):
            mcu.set_led(arg.lower() == "on")
            print(f"Set LED {'ON' if arg.lower() == 'on' else 'OFF'}")
        elif cmd == "restore":
            mcu.restore()
            print("Restored healthy sensor flags")
        else:
            print(f"Unknown command: {line!r} (type 'help')")


async def _run(ipc_dir: Path, cv_interval_s: float) -> None:
    daemon = SimulationDaemon(ipc_dir, cv_interval_s=cv_interval_s)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    await daemon.start()
    cli_task = asyncio.create_task(_interactive_cli(daemon, stop_event), name="sim-cli")
    try:
        await stop_event.wait()
    finally:
        cli_task.cancel()
        await asyncio.gather(cli_task, return_exceptions=True)
        await daemon.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EAA standalone hardware simulation daemon.")
    parser.add_argument(
        "--ipc-dir",
        default=None,
        help="IPC directory (default: EAA_IPC_DIR or /tmp/eaa)",
    )
    parser.add_argument(
        "--cv-interval",
        type=float,
        default=4.0,
        help="Seconds between simulated PCB cv.frame events while RUNNING (default: 4.0)",
    )
    parser.add_argument("--log-level", default=os.environ.get("EAA_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        handlers=[_PromptSafeHandler()],
    )
    ipc_dir = Path(args.ipc_dir).expanduser() if args.ipc_dir else default_ipc_dir()
    try:
        asyncio.run(_run(ipc_dir, args.cv_interval))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
