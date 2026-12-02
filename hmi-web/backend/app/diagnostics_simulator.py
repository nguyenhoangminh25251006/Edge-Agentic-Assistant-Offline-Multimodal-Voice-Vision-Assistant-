"""Synthetic hardware and container telemetry for the diagnostic dashboard."""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any, Literal

SimulationProfile = Literal["UNO_Q_TARGET", "PI_3B_BASELINE"]

# Change this constant in code to run the alternate benchmark profile.
ACTIVE_PROFILE: SimulationProfile = "PI_3B_BASELINE"
TICK_SECONDS = 0.05
BUFFER_CAPACITY = 4096

_PROFILES: dict[SimulationProfile, dict[str, Any]] = {
    "UNO_Q_TARGET": {
        "host_model": "Qualcomm QRB2210 · Arduino UNO Q",
        "cpu_range": (26.0, 48.5),
        "ram_range": (0.48, 0.72),
        "ram_total_gb": 2.0,
        "storage_used_gb": 185.3,
        "storage_total_gb": 256.0,
        "rtt_range": (4.1, 11.8),
        "containers": [
            ("container-web", "HMI Dashboard & FastAPI Web Gateway", (3.1, 5.8), (68, 76)),
            ("container-orchestrator", "System Core, FSM & Safety Arbiter", (4.6, 8.2), (118, 132)),
            ("container-cv", "V4L2 Video Ingest & YOLOv8n Inference", (22.4, 32.8), (215, 248)),
            ("container-stt", "Audio VAD & Vosk Speech Engine", (7.2, 14.1), (128, 152)),
            ("container-tts", "Piper Synthesizer & ALSA Playback", (0.2, 0.2), (45, 58)),
        ],
    },
    "PI_3B_BASELINE": {
        "host_model": "Broadcom BCM2837 · Raspberry Pi 3B",
        "cpu_range": (62.0, 89.5),
        "ram_range": (0.68, 0.84),
        "ram_total_gb": 1.0,
        "storage_used_gb": 24.2,
        "storage_total_gb": 32.0,
        "rtt_range": (12.4, 38.5),
        "containers": [
            ("container-web", "HMI Dashboard & FastAPI Web Gateway", (8.2, 14.5), (82, 95)),
            ("container-orchestrator", "System Core, FSM & Safety Arbiter", (12.5, 22.0), (142, 165)),
            ("container-cv", "V4L2 Video Ingest & YOLOv8n Inference", (38.0, 58.0), (240, 285)),
            ("container-stt", "Audio VAD & Vosk Speech Engine", (15.0, 28.5), (155, 180)),
            ("container-tts", "Piper Synthesizer & ALSA Playback", (0.5, 0.5), (52, 68)),
        ],
    },
}


class DiagnosticsSimulator:
    """Produce synchronized synthetic dashboard frames without blocking the app."""

    def __init__(self, profile: SimulationProfile | None = None) -> None:
        self._profile = profile or ACTIVE_PROFILE
        self._rng = random.Random()
        self._started_at = time.monotonic()
        self._frames_total = 10_420
        self._latencies: deque[float] = deque(maxlen=100)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._task: asyncio.Task[None] | None = None
        self._latest = self._make_frame()

    @property
    def profile(self) -> SimulationProfile:
        return self._profile

    @property
    def latest(self) -> dict[str, Any]:
        return self._latest

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        queue.put_nowait(self._latest)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="diagnostics-simulator")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        while True:
            self._publish(self._make_frame())
            next_tick += TICK_SECONDS
            await asyncio.sleep(max(0.0, next_tick - loop.time()))

    def _publish(self, frame: dict[str, Any]) -> None:
        self._latest = frame
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(frame)

    def _make_frame(self) -> dict[str, Any]:
        spec = _PROFILES[self._profile]
        rng = self._rng
        containers = []
        speech_active = rng.random() < 0.08
        for name, role, cpu_range, ram_range in spec["containers"]:
            cpu = (
                8.5 if self._profile == "UNO_Q_TARGET" else 18.2
            ) if name == "container-tts" and speech_active else rng.uniform(*cpu_range)
            containers.append(
                {
                    "name": name,
                    "role": role,
                    "status": "RUNNING",
                    "cpu_percent": round(cpu, 1),
                    "ram_mb": rng.randint(*ram_range),
                    "uptime": f"Up {38 + int((time.monotonic() - self._started_at) // 60)}m",
                }
            )

        ram_used_gb = round(rng.uniform(*spec["ram_range"]), 2)
        ram_total_gb = spec["ram_total_gb"]
        rtt = round(rng.uniform(*spec["rtt_range"]), 2)
        self._latencies.append(rtt)
        latency_mean = sum(self._latencies) / len(self._latencies)
        latency_std = math.sqrt(
            sum((sample - latency_mean) ** 2 for sample in self._latencies) / len(self._latencies)
        )
        self._frames_total += 1
        photoelectric_clear = rng.random() >= 0.15
        pwm = rng.uniform(20.0, 35.0)
        current = rng.uniform(0.72, 1.15)
        elapsed = time.monotonic() - self._started_at

        return {
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "system_state": "RUNNING",
            "profile": self._profile,
            "host_mpu": {
                "model": spec["host_model"],
                "cpu_percent": round(rng.uniform(*spec["cpu_range"]), 1),
                "ram_used_gb": ram_used_gb,
                "ram_total_gb": ram_total_gb,
                "ram_percent": round(ram_used_gb / ram_total_gb * 100, 1),
                "storage_used_gb": spec["storage_used_gb"],
                "storage_total_gb": spec["storage_total_gb"],
                "storage_percent": round(spec["storage_used_gb"] / spec["storage_total_gb"] * 100),
            },
            "containers": containers,
            "ipc_bridge": {
                "status": "ACTIVE & SYNCHRONIZED",
                "heartbeat_ms": 100,
                "round_trip_ms": rtt,
                "round_trip_mean_ms": round(latency_mean, 2),
                "round_trip_std_ms": round(latency_std, 2),
                "sla_max_ms": 15.0,
                "frames_total": self._frames_total,
                "crc_passes": self._frames_total,
                "dropped": 0,
                "outbound_buffer_bytes": rng.randint(256, 1024),
                "inbound_buffer_bytes": rng.randint(680, 2150),
                "buffer_capacity_bytes": BUFFER_CAPACITY,
                "histogram": self._latency_histogram(),
            },
            "mcu_hardware_io": {
                "di0_estop": {"value": "CLOSED", "state": "OK"},
                "di1_photoelectric": {
                    "value": "CLEAR" if photoelectric_clear else "BLOCKED",
                    "state": "OK",
                },
                "pwm0_motor": {"value": f"{pwm:.1f}%", "state": "OK"},
                "adc0_current": {"value": f"{current:.2f} A", "state": "OK"},
                "power_rails": {
                    "mpu_core_1_8v": f"{rng.uniform(1.79, 1.81):.2f} V",
                    "mcu_core_3_3v": f"{rng.uniform(3.28, 3.32):.2f} V",
                    "motor_power_24_0v": f"{rng.uniform(23.85, 24.15):.2f} V",
                },
                "sample_rate_hz": 200,
                "display_rate_hz": 20,
            },
            "simulation": {"elapsed_seconds": round(elapsed, 1), "tick_hz": 20},
        }

    def _latency_histogram(self) -> list[dict[str, int | str]]:
        edges = (5, 10, 15, 25)
        labels = ("<5", "5-10", "10-15", "15-25", ">25")
        counts = [0] * len(labels)
        for latency in self._latencies:
            index = next((i for i, edge in enumerate(edges) if latency < edge), len(edges))
            counts[index] += 1
        return [{"label": label, "count": count} for label, count in zip(labels, counts)]