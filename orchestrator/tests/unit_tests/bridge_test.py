"""Unit tests for B-03 binary codec, McuBridgeWorker, and SimulatedMcu."""

from __future__ import annotations

import asyncio
import struct
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ORCH_DIR = str(_REPO_ROOT / "orchestrator")
if _ORCH_DIR not in sys.path:
    sys.path.insert(0, _ORCH_DIR)
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bridge import codec
from bridge.transport import MockMcuTransport, TcpSocketTransport, cobs_decode, cobs_encode
from bridge.worker import McuBridgeWorker
from schemas.bridge import (
    LinkState,
    McuEventFrame,
    McuEventKind,
    McuState,
    TelemetryFrame,
    VoiceEventFrame,
)
from schemas.fsm import Action
from simulation.mcu_sim import SimulatedMcu


# ---------------------------------------------------------------------------
# B-03 v1.0 / v1.1 binary codec tests
# ---------------------------------------------------------------------------


def test_crc_check_vector() -> None:
    """Verify standard test vector: crc16("123456789") == 0x29B1."""
    assert codec.crc16_ccitt_false(b"123456789") == 0x29B1


def test_newer_seq_basic() -> None:
    assert codec.newer_seq(1, 0) is True
    assert codec.newer_seq(0, 1) is False
    assert codec.newer_seq(100, 99) is True
    assert codec.newer_seq(99, 100) is False


def test_newer_seq_wraparound() -> None:
    """Sequence wraps at 65536. 0 is newer than 65535."""
    assert codec.newer_seq(0, 65535) is True
    assert codec.newer_seq(1, 65530) is True
    assert codec.newer_seq(65535, 0) is False


def test_encode_decode_heartbeat() -> None:
    hb = codec.encode_heartbeat(seq=1, ack=0, tick_ms=1000, mpu_state=1)
    assert hb[0] == codec.MAGIC
    assert hb[1] == codec.MT_HEARTBEAT

    dec = codec.decode_frame(hb)
    assert dec is not None
    msg_type, seq, ack, tick_ms, flags, payload = dec
    assert msg_type == codec.MT_HEARTBEAT
    assert seq == 1
    assert ack == 0
    assert tick_ms == 1000
    assert len(payload) == 1
    assert payload[0] == 1


def test_encode_decode_run() -> None:
    run = codec.encode_run(seq=2, ack=1, tick_ms=2000, cmd_id=7, ttl_ms=500, kind=0, setpoint_mms=120)
    assert run[0] == codec.MAGIC
    assert run[1] == codec.MT_RUN

    dec = codec.decode_frame(run)
    assert dec is not None
    msg_type, seq, ack, tick_ms, flags, payload = dec
    assert msg_type == codec.MT_RUN
    assert seq == 2
    assert ack == 1
    cmd_id, ttl, kind, sp = struct.unpack_from("<HHBH", payload)
    assert cmd_id == 7
    assert ttl == 500
    assert kind == 0
    assert sp == 120


def test_spec_vector_telemetry() -> None:
    """Verify exact 27-byte test vector from Section 9 of B-03 spec."""
    raw = bytes.fromhex(
        "aa 90 28 00 02 00 88 13 00 00 37 0d 02 00 78 00 76 00 52 03 56 01 80 76 00 17 6f"
    )
    dec = codec.decode_frame(raw)
    assert dec is not None
    tf = codec.decode_telemetry(*dec)
    assert tf is not None
    assert tf.mcu_state == McuState.RUNNING
    assert tf.setpoint_mms == 120
    assert tf.speed_mms == 118
    assert tf.current_ma == 850
    assert tf.temp_c10 == 342
    assert tf.flags == 0x37


def test_bad_magic_rejected() -> None:
    raw = bytearray(codec.encode_heartbeat(seq=1, ack=0, tick_ms=1000, mpu_state=1))
    raw[0] = 0x55
    assert codec.decode_frame(bytes(raw)) is None


def test_bad_crc_rejected() -> None:
    raw = bytearray(codec.encode_heartbeat(seq=1, ack=0, tick_ms=1000, mpu_state=1))
    raw[-1] ^= 0xFF
    assert codec.decode_frame(bytes(raw)) is None


def test_oversized_payload_rejected() -> None:
    with pytest.raises(ValueError):
        codec.encode_frame(
            msg_type=0x10,
            seq=1,
            ack=0,
            tick_ms=1000,
            flags=0,
            payload=b"\x00" * 45,
        )


def test_encode_decode_voice_event() -> None:
    """Verify B-03 v1.1 0x93 VOICE_EVENT encoding and decoding."""
    frame_bytes = codec.encode_voice_event(
        seq=10,
        ack=5,
        tick_ms=12345,
        flags=0x40,
        kind=0,
        confidence_pct=92,
        event_seq=1,
        mcu_state=int(McuState.RUNNING),
        model_ver=0x0100,
    )
    dec = codec.decode_frame(frame_bytes)
    assert dec is not None
    msg_type, seq, ack, tick_ms, flags, payload = dec
    assert msg_type == codec.MT_VOICE_EVENT
    assert seq == 10
    assert ack == 5
    assert flags == 0x40

    ve = codec.decode_voice_event(msg_type, seq, ack, tick_ms, flags, payload)
    assert ve is not None
    assert ve.kind == 0
    assert ve.confidence_pct == 92
    assert ve.event_seq == 1
    assert ve.mcu_state == McuState.RUNNING
    assert ve.model_ver == 0x0100


def test_hello_ack_v11_format() -> None:
    """Verify B-03 v1.1 7-byte HELLO_ACK decoding with u16 boot_id."""
    payload = struct.pack(
        "<BHHBB",
        codec.PROTO_VER,
        0x1234,
        0x0101,
        int(McuState.STOPPED),
        0x00,
    )
    frame = codec.encode_frame(
        msg_type=codec.MT_HELLO_ACK,
        seq=1,
        ack=1,
        tick_ms=100,
        flags=0x00,
        payload=payload,
    )
    dec = codec.decode_frame(frame)
    assert dec is not None
    ha = codec.decode_hello_ack(*dec)
    assert ha is not None
    assert ha.proto_ver == codec.PROTO_VER
    assert ha.mcu_boot_id == 0x1234
    assert ha.fw_ver == 0x0101
    assert ha.mcu_state == McuState.STOPPED
    assert ha.fault_reason == 0


# ---------------------------------------------------------------------------
# McuBridgeWorker + MockMcu tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hello_handshake() -> None:
    mpu_tr, mcu_tr = MockMcuTransport.linked_pair()
    mock = SimulatedMcu(mcu_tr)
    worker = McuBridgeWorker(mpu_tr, hello_retry_interval_s=0.1)

    await mock.start()
    await worker.start()

    try:
        await asyncio.sleep(0.3)
        assert worker.link_state == LinkState.UP
        assert worker.health.mcu_boot_id == 0x1234
    finally:
        await worker.stop()
        await mock.stop()


@pytest.mark.asyncio
async def test_telemetry_streaming() -> None:
    mpu_tr, mcu_tr = MockMcuTransport.linked_pair()
    mock = SimulatedMcu(mcu_tr)
    received_telemetry: list[TelemetryFrame] = []

    async def on_telem(tf: TelemetryFrame) -> None:
        received_telemetry.append(tf)

    worker = McuBridgeWorker(mpu_tr, telemetry_listener=on_telem, hello_retry_interval_s=0.1)

    await mock.start()
    await worker.start()

    try:
        await asyncio.sleep(0.4)
        assert len(received_telemetry) >= 2
        assert received_telemetry[-1].current_ma == 850
        assert worker.health.telemetry_frames_rx >= 2
    finally:
        await worker.stop()
        await mock.stop()


@pytest.mark.asyncio
async def test_command_execution() -> None:
    mpu_tr, mcu_tr = MockMcuTransport.linked_pair()
    mock = SimulatedMcu(mcu_tr)
    worker = McuBridgeWorker(mpu_tr)

    await mock.start()
    await worker.start()

    try:
        await asyncio.sleep(0.2)
        ack = await worker.send_action(Action.START, setpoint_mms=150)
        assert ack is not None
        assert ack.result == 0
        assert mock.mcu_state.name == "RUNNING"
        assert mock.setpoint_mms == 150

        ack_speed = await worker.send_action(Action.SET_SPEED, setpoint_mms=300)
        assert ack_speed is not None
        assert ack_speed.result == 0
        assert mock.setpoint_mms == 300

        ack_stop = await worker.send_action(Action.STOP)
        assert ack_stop is not None
        assert ack_stop.result == 0
        assert mock.mcu_state.name == "STOPPED"
    finally:
        await worker.stop()
        await mock.stop()


@pytest.mark.asyncio
async def test_tcp_socket_transport_cobs_roundtrip() -> None:
    received: list[bytes] = []

    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        frame = await reader.readuntil(b"\x00")
        decoded = cobs_decode(frame[:-1])
        assert decoded is not None
        received.append(decoded)
        writer.write(cobs_encode(b"reply") + b"\x00")
        await writer.drain()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    transport = TcpSocketTransport("127.0.0.1", port)
    try:
        await transport.open()
        await transport.send(b"request")
        assert await transport.recv() == b"reply"
        assert received == [b"request"]
    finally:
        await transport.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_mcu_event_and_event_ack() -> None:
    mpu_tr, mcu_tr = MockMcuTransport.linked_pair()
    mock = SimulatedMcu(mcu_tr)
    events_received: list[McuEventFrame] = []

    async def on_event(ev: McuEventFrame) -> None:
        events_received.append(ev)

    worker = McuBridgeWorker(mpu_tr, mcu_event_listener=on_event)

    await mock.start()
    await worker.start()

    try:
        await asyncio.sleep(0.2)
        mock.inject_jam()
        await asyncio.sleep(0.2)

        assert len(events_received) >= 1
        assert events_received[0].event_kind == McuEventKind.JAM_DETECTED
        assert worker.health.event_acks_sent >= 1
    finally:
        await worker.stop()
        await mock.stop()


@pytest.mark.asyncio
async def test_link_loss_detection() -> None:
    mpu_tr, mcu_tr = MockMcuTransport.linked_pair()
    mock = SimulatedMcu(mcu_tr)
    link_lost_called = False

    async def on_link_lost() -> None:
        nonlocal link_lost_called
        link_lost_called = True

    worker = McuBridgeWorker(
        mpu_tr,
        stale_threshold_ms=100.0,
        lost_threshold_ms=250.0,
        link_lost_callback=on_link_lost,
    )

    await mock.start()
    await worker.start()

    try:
        await asyncio.sleep(0.2)
        assert worker.link_state == LinkState.UP

        await mock.stop()

        await asyncio.sleep(0.35)
        assert worker.link_state == LinkState.LOST
        assert link_lost_called is True
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_voice_event_received_and_acked() -> None:
    """Verify B-03 v1.1 0x93 VOICE_EVENT is decoded, triggers EVENT_ACK, and calls listener."""
    mpu_tr, mcu_tr = MockMcuTransport.linked_pair()
    mock = SimulatedMcu(mcu_tr)
    voice_events: list[VoiceEventFrame] = []

    async def on_voice_event(ve: VoiceEventFrame) -> None:
        voice_events.append(ve)

    worker = McuBridgeWorker(mpu_tr, voice_event_listener=on_voice_event)

    await mock.start()
    await worker.start()

    try:
        await asyncio.sleep(0.2)
        mock.emit_voice_event(kind=1, confidence_pct=95, model_ver=0x0100)
        await asyncio.sleep(0.2)

        assert len(voice_events) >= 1
        assert voice_events[0].kind == 1
        assert voice_events[0].confidence_pct == 95
        assert worker.health.event_acks_sent >= 1
        assert mock.mcu_state.name == "STOPPED"
    finally:
        await worker.stop()
        await mock.stop()
