"""ZeroMQ clients for transmitting structured voice events and subscribing to TTS playback status."""
import os
import time
from typing import Callable, Optional
import zmq  # type: ignore

try:
    from config import (
        ENABLE_TTS_MUTE_GATE,
        TTS_GATE_FAILSAFE_PAD_S,
        TTS_MUTE_COOLDOWN_MS,
        ZMQ_ENDPOINT,
        ZMQ_TTS_STATUS_ENDPOINT,
    )
except ImportError:
    from .config import (
        ENABLE_TTS_MUTE_GATE,
        TTS_GATE_FAILSAFE_PAD_S,
        TTS_MUTE_COOLDOWN_MS,
        ZMQ_ENDPOINT,
        ZMQ_TTS_STATUS_ENDPOINT,
    )


class ZMQPusher:
    """Publishes voice pipeline events over a ZeroMQ PUSH socket."""

    def __init__(self, endpoint: str = ZMQ_ENDPOINT) -> None:
        self._context = zmq.Context()
        self._socket = self._context.socket(zmq.PUSH)

        # Set send queue limit to avoid unbounded memory growth
        self._socket.setsockopt(zmq.SNDHWM, 50)
        # Discard unsent messages immediately upon socket close
        self._socket.setsockopt(zmq.LINGER, 0)

        # Create target directory for UNIX domain sockets if needed
        if endpoint.startswith("ipc://"):
            ipc_path = endpoint[len("ipc://"):]
            os.makedirs(os.path.dirname(ipc_path), exist_ok=True)

        self._socket.connect(endpoint)
        self.endpoint = endpoint
        print(f"[zmq_client] Connected to {endpoint}")

    def publish_event(self, event) -> None:
        """Serialize a Pydantic event object to JSON and send it over the socket."""
        self._socket.send_json(event.model_dump())

    def close(self) -> None:
        """Close the socket and terminate the ZeroMQ context."""
        self._socket.close()
        self._context.term()
        print("[zmq_client] Socket closed.")


class TTSPlaybackGate:
    """Half-duplex speaker-to-mic gate subscribing to TTSStatusEvent on tts_status.pub.

    Mutes STT VAD/Vosk ingestion while TTS is speaking (QUEUED/STARTED) and holds a
    post-playback tail cooldown (default 400 ms) after COMPLETED/PREEMPTED to absorb
    room reverberation and audio-server buffer drain. Includes a per-request fail-safe
    expiry so a crashed TTS process can never permanently mute the microphone.
    """

    def __init__(
        self,
        endpoint: str = ZMQ_TTS_STATUS_ENDPOINT,
        *,
        enabled: bool = ENABLE_TTS_MUTE_GATE,
        cooldown_ms: float = TTS_MUTE_COOLDOWN_MS,
        failsafe_pad_s: float = TTS_GATE_FAILSAFE_PAD_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.endpoint = endpoint
        self.enabled = bool(enabled)
        self._cooldown_s = max(0.0, float(cooldown_ms) / 1000.0)
        self._failsafe_pad_s = max(0.5, float(failsafe_pad_s))
        self._clock = clock

        self._active_requests: dict[str, float] = {}
        self._cooldown_until: float = 0.0
        self._context: Optional[zmq.Context] = None
        self._socket: Optional[zmq.Socket] = None

        if self.enabled:
            self._context = zmq.Context()
            sock = self._context.socket(zmq.SUB)
            sock.setsockopt(zmq.RCVHWM, 100)
            sock.setsockopt(zmq.LINGER, 0)
            sock.setsockopt_string(zmq.SUBSCRIBE, "")
            if endpoint.startswith("ipc://"):
                ipc_path = endpoint[len("ipc://"):]
                os.makedirs(os.path.dirname(ipc_path), exist_ok=True)
            sock.connect(endpoint)
            self._socket = sock
            print(
                f"[tts_gate] Subscribed to {endpoint} "
                f"(cooldown={cooldown_ms:.0f} ms, failsafe_pad={self._failsafe_pad_s:.1f} s)"
            )

    def handle_event(self, data: dict, now: Optional[float] = None) -> None:
        """Apply a parsed TTSStatusEvent dictionary to the gate state."""
        if not self.enabled or not isinstance(data, dict):
            return
        t = self._clock() if now is None else now
        status = str(data.get("status", "")).upper()
        req_id = str(data.get("request_id", "")).strip()
        if not req_id:
            return

        try:
            duration_s = float(data.get("duration_s") or 0.0)
        except (TypeError, ValueError):
            duration_s = 0.0

        if status in ("QUEUED", "STARTED"):
            self._active_requests[req_id] = t + max(duration_s, 1.0) + self._failsafe_pad_s
        elif status in ("COMPLETED", "PREEMPTED", "FAILED"):
            was_active = self._active_requests.pop(req_id, None) is not None
            if status == "COMPLETED" or was_active:
                self._cooldown_until = max(self._cooldown_until, t + self._cooldown_s)

    def poll(self, now: Optional[float] = None) -> bool:
        """Drain pending ZeroMQ status frames non-blockingly and return True if mic should be muted."""
        if not self.enabled:
            return False

        t = self._clock() if now is None else now
        if self._socket is not None:
            while True:
                try:
                    payload = self._socket.recv_json(flags=zmq.NOBLOCK)
                except zmq.Again:
                    break
                except Exception:
                    break
                self.handle_event(payload, now=t)

        # Expire stale active requests if TTS crashed or missed a terminal status event
        if self._active_requests:
            expired = [rid for rid, exp in self._active_requests.items() if exp <= t]
            for rid in expired:
                del self._active_requests[rid]

        return bool(self._active_requests) or (t < self._cooldown_until)

    def close(self) -> None:
        """Close the ZeroMQ SUB socket and context."""
        if self._socket is not None:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None
        if self._context is not None:
            try:
                self._context.term()
            except Exception:
                pass
            self._context = None
