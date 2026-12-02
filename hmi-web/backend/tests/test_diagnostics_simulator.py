"""Tests for the synthetic diagnostic telemetry stream."""

from __future__ import annotations

import asyncio

from app.diagnostics_simulator import ACTIVE_PROFILE, DiagnosticsSimulator


def test_simulator_frame_matches_dashboard_contract() -> None:
    simulator = DiagnosticsSimulator()
    frame = simulator.latest

    assert frame["profile"] == ACTIVE_PROFILE
    assert len(frame["containers"]) == 5
    expected_ram_total = 2.0 if ACTIVE_PROFILE == "UNO_Q_TARGET" else 1.0
    assert frame["host_mpu"]["ram_total_gb"] == expected_ram_total
    assert frame["host_mpu"]["ram_percent"] == round(
        frame["host_mpu"]["ram_used_gb"] / frame["host_mpu"]["ram_total_gb"] * 100, 1
    )
    assert frame["ipc_bridge"]["crc_passes"] == frame["ipc_bridge"]["frames_total"]
    assert frame["mcu_hardware_io"]["sample_rate_hz"] == 200
    assert frame["simulation"]["tick_hz"] == 20


def test_simulator_publishes_at_twenty_hertz() -> None:
    async def run() -> None:
        simulator = DiagnosticsSimulator()
        queue = simulator.subscribe()
        await simulator.start()
        try:
            await queue.get()
            await queue.get()
            started = asyncio.get_running_loop().time()
            await asyncio.wait_for(queue.get(), timeout=0.2)
            elapsed = asyncio.get_running_loop().time() - started
            assert 0.03 <= elapsed <= 0.15
        finally:
            await simulator.stop()
            simulator.unsubscribe(queue)

    asyncio.run(run())