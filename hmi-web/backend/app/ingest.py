"""ZeroMQ ingest: orchestrator HMI PUB socket -> HmiState -> WebSocket clients.

Wire format (multipart messages on the ``hmi.pub`` PUB socket):

=====================  ==========================================================
Topic (part 1)          Remaining parts
=====================  ==========================================================
``hmi.telemetry``       JSON :class:`TelemetrySnapshot`
``hmi.state``           JSON :class:`StateChange`
``hmi.event``           JSON :class:`HmiEvent`
``hmi.inspection``      JSON :class:`InspectionResult`
``hmi.cv_detection``    JSON :class:`CvDetectionSnapshot`
``hmi.voice``           JSON :class:`VoiceEntry`
``hmi.voice_status``    JSON :class:`VoiceStatus`
``hmi.diagnostics``     JSON :class:`DiagnosticsSnapshot`
``hmi.frame``           JSON :class:`FrameMeta`, JPEG bytes
``hmi.snapshot``        JSON :class:`SnapshotMeta`, JPEG bytes
=====================  ==========================================================

The TTS audio publisher uses a separate socket and sends
``tts.audio`` metadata JSON plus raw mono Int16 PCM.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable
from typing import Any

import zmq
import zmq.asyncio
from pydantic import BaseModel, ValidationError

from .config import Settings
from .schemas import (
    CvDetectionSnapshot,
    DiagnosticsSnapshot,
    FrameMeta,
    FsmState,
    HmiEvent,
    InspectionResult,
    SnapshotMeta,
    StateChange,
    TelemetrySnapshot,
    VoiceEntry,
    VoiceStatus,
)
from .state import Frame, HmiState

LOGGER = logging.getLogger("eaa.hmi.ingest")

MAX_JSON_BYTES = 256 * 1024
MAX_JPEG_BYTES = 4 * 1024 * 1024
MAX_TTS_AUDIO_BYTES = 2 * 1024 * 1024
MAX_TTS_AUDIO_METADATA_BYTES = 1024


class OrchestratorIngest:
    def __init__(self, settings: Settings, state: HmiState, context: zmq.asyncio.Context) -> None:
        self._settings = settings
        self._state = state
        self._context = context
        self._socket: zmq.asyncio.Socket | None = None
        self._audio_socket: zmq.asyncio.Socket | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self.stats: dict[str, int] = {"received": 0, "invalid": 0, "unknown_topic": 0}

        self._json_handlers: dict[str, tuple[type[BaseModel], Callable[[Any], None]]] = {
            "hmi.telemetry": (TelemetrySnapshot, state.set_telemetry),
            "hmi.state": (StateChange, state.set_state),
            "hmi.event": (HmiEvent, state.add_event),
            "hmi.inspection": (InspectionResult, state.set_inspection),
            "hmi.cv_detection": (CvDetectionSnapshot, state.set_cv_detection),
            "hmi.voice": (VoiceEntry, state.add_voice),
            "hmi.voice_status": (VoiceStatus, state.set_voice_status),
            "hmi.diagnostics": (DiagnosticsSnapshot, state.set_diagnostics),
        }

    async def start(self) -> None:
        endpoint = self._settings.hmi_sub_endpoint
        if endpoint.startswith("ipc://"):
            os.makedirs(os.path.dirname(endpoint[len("ipc://") :]), exist_ok=True)
        socket = self._context.socket(zmq.SUB)
        socket.setsockopt(zmq.LINGER, 0)
        socket.setsockopt(zmq.RCVHWM, 1000)
        socket.setsockopt(zmq.SUBSCRIBE, b"hmi.")
        socket.connect(endpoint)
        self._socket = socket
        audio_endpoint = self._settings.tts_audio_sub_endpoint
        if audio_endpoint.startswith("ipc://"):
            os.makedirs(os.path.dirname(audio_endpoint[len("ipc://") :]), exist_ok=True)
        audio_socket = self._context.socket(zmq.SUB)
        audio_socket.setsockopt(zmq.LINGER, 0)
        audio_socket.setsockopt(zmq.RCVHWM, 4)
        audio_socket.setsockopt(zmq.SUBSCRIBE, b"tts.audio")
        audio_socket.connect(audio_endpoint)
        self._audio_socket = audio_socket
        self._tasks = [
            asyncio.create_task(self._recv_loop(), name="hmi-ingest"),
            asyncio.create_task(self._audio_recv_loop(), name="hmi-tts-audio-ingest"),
            asyncio.create_task(self._watchdog(), name="hmi-watchdog"),
        ]
        LOGGER.info("Subscribed to orchestrator HMI feed at %s", endpoint)
        LOGGER.info("Subscribed to TTS audio feed at %s", audio_endpoint)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        if self._socket is not None:
            self._socket.close(linger=0)
            self._socket = None
        if self._audio_socket is not None:
            self._audio_socket.close(linger=0)
            self._audio_socket = None

    async def _recv_loop(self) -> None:
        assert self._socket is not None
        while True:
            try:
                parts = await self._socket.recv_multipart()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("ZeroMQ receive failed")
                await asyncio.sleep(0.5)
                continue
            try:
                await self._dispatch(parts)
            except Exception:
                self.stats["invalid"] += 1
                LOGGER.exception("Failed to handle HMI message")

    async def _audio_recv_loop(self) -> None:
        assert self._audio_socket is not None
        while True:
            try:
                parts = await self._audio_socket.recv_multipart()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("TTS audio receive failed")
                await asyncio.sleep(0.5)
                continue
            try:
                self._dispatch_tts_audio(parts)
            except Exception:
                LOGGER.exception("Failed to handle TTS audio message")

    def _dispatch_tts_audio(self, parts: list[bytes]) -> None:
        if len(parts) != 3 or parts[0] != b"tts.audio":
            LOGGER.warning("Invalid TTS audio frame shape")
            return
        metadata_raw, pcm = parts[1], parts[2]
        if (
            len(metadata_raw) > MAX_TTS_AUDIO_METADATA_BYTES
            or not pcm
            or len(pcm) > MAX_TTS_AUDIO_BYTES
            or len(pcm) % 2
        ):
            LOGGER.warning("Invalid TTS audio payload size")
            return
        try:
            metadata = json.loads(metadata_raw)
        except (ValueError, UnicodeDecodeError):
            LOGGER.warning("Invalid TTS audio metadata JSON")
            return
        if not isinstance(metadata, dict):
            LOGGER.warning("Invalid TTS audio metadata object")
            return
        request_id = metadata.get("request_id")
        sample_rate = metadata.get("sample_rate")
        preempt = metadata.get("preempt")
        if (
            not isinstance(request_id, str)
            or not request_id
            or isinstance(sample_rate, bool)
            or not isinstance(sample_rate, int)
            or not 8000 <= sample_rate <= 48000
            or not isinstance(preempt, bool)
        ):
            LOGGER.warning("Invalid TTS audio metadata fields")
            return

        encoded_metadata = json.dumps(
            {"request_id": request_id, "sample_rate": sample_rate, "preempt": preempt},
            separators=(",", ":"),
        ).encode("utf-8")
        frame = len(encoded_metadata).to_bytes(4, "big") + encoded_metadata + pcm
        self._state.broadcast_tts_audio(frame)

    async def _dispatch(self, parts: list[bytes]) -> None:
        if len(parts) < 2:
            self.stats["invalid"] += 1
            return
        topic = parts[0].decode("utf-8", errors="replace")
        self.stats["received"] += 1
        self._state.touch()

        if topic in ("hmi.frame", "hmi.snapshot"):
            if len(parts) < 3 or len(parts[2]) > MAX_JPEG_BYTES:
                self.stats["invalid"] += 1
                return
            meta_raw = self._load_json(parts[1])
            if meta_raw is None:
                return
            try:
                if topic == "hmi.frame":
                    meta = FrameMeta.model_validate(meta_raw)
                    await self._state.set_frame(Frame(jpeg=parts[2], meta=meta))
                else:
                    snap = SnapshotMeta.model_validate(meta_raw)
                    self._state.put_snapshot(snap.event_id, parts[2])
            except ValidationError as exc:
                self.stats["invalid"] += 1
                LOGGER.warning("Invalid %s metadata: %s", topic, exc.errors(include_url=False))
            return

        handler = self._json_handlers.get(topic)
        if handler is None:
            self.stats["unknown_topic"] += 1
            return
        raw = self._load_json(parts[1])
        if raw is None:
            return
        model, apply = handler
        try:
            apply(model.model_validate(raw))
        except ValidationError as exc:
            self.stats["invalid"] += 1
            LOGGER.warning("Invalid %s payload: %s", topic, exc.errors(include_url=False))

    def _load_json(self, data: bytes) -> Any | None:
        if len(data) > MAX_JSON_BYTES:
            self.stats["invalid"] += 1
            return None
        try:
            return json.loads(data)
        except (ValueError, UnicodeDecodeError):
            self.stats["invalid"] += 1
            return None

    async def _watchdog(self) -> None:
        """Track orchestrator liveness, SQLite availability, and camera staleness once per second."""
        camera_online = False
        while True:
            await asyncio.sleep(1.0)
            last = self._state.connection.last_message_at
            connected = last is not None and (time.time() - last) <= self._settings.stale_after_s
            db_ready = bool(self._settings.db_path and self._settings.db_path.exists())
            if not db_ready and self._state.events:
                self._state.events.clear()
            self._state.set_connection(
                orchestrator_connected=connected,
                database_available=db_ready,
            )
            if not connected and (
                self._state.fsm is None or self._state.fsm.current != FsmState.IDLE
            ):
                self._state.set_state(
                    StateChange(
                        current=FsmState.IDLE,
                        origin="system",
                        reason="orchestrator_offline",
                    )
                )
            cam = self._state.camera_status()
            if cam.online or cam.online != camera_online:
                camera_online = cam.online
                self._state.notify_camera()
