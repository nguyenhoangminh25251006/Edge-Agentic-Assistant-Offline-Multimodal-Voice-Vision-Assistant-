"""capture.py — Frame ingress for UVC default and ZMQ PULL drain-newest (§2.2)."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import zmq

LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class CapturedFrame:
    """Latest captured frame + encoded JPEG (if available) and metadata."""

    frame_bgr: np.ndarray
    jpeg_bytes: bytes
    width: int
    height: int
    captured_at: float
    camera_id: str
    fps: float


def drain_newest_multipart(sock: zmq.Socket) -> tuple[dict[str, Any], bytes] | None:
    """Drain all immediately available complete multipart messages from ``cv.frames``.

    Normative rule (§2.2):
    Setting ``RCVHWM=2`` bounds ZeroMQ's receive queue depth but does NOT guarantee
    ZeroMQ discards the oldest multipart message under burst load. Therefore,
    drain all immediately available complete multipart messages and return ONLY
    the newest valid ``(meta_dict, jpeg_bytes)`` pair. Never mix metadata from
    one multipart message with JPEG payload from another.
    """
    newest: tuple[dict[str, Any], bytes] | None = None
    while True:
        try:
            parts = sock.recv_multipart(flags=zmq.NOBLOCK)
        except zmq.Again:
            break
        if len(parts) < 2:
            continue
        meta_raw, jpeg_raw = parts[0], parts[1]
        if not jpeg_raw:
            continue
        try:
            meta = json.loads(meta_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        newest = (meta, bytes(jpeg_raw))
    return newest


class UvcFrameSource:
    """Background UVC/OpenCV capture thread with latest-frame overwrite."""

    def __init__(
        self,
        *,
        device: str = "/dev/video0",
        camera_id: str = "cam0",
        width: int = 640,
        height: int = 480,
        fps: float = 15.0,
        jpeg_quality: int = 80,
    ) -> None:
        self._device = device
        self._camera_id = camera_id
        self._width = width
        self._height = height
        self._fps = fps
        self._jpeg_quality = max(10, min(100, jpeg_quality))
        self._lock = threading.Lock()
        self._latest: CapturedFrame | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="cv-uvc-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def latest(self) -> CapturedFrame | None:
        with self._lock:
            return self._latest

    def _loop(self) -> None:
        import cv2

        encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), self._jpeg_quality]
        dev: int | str = int(self._device) if self._device.isdigit() else self._device
        cap = cv2.VideoCapture(dev, cv2.CAP_V4L2) if isinstance(dev, str) else cv2.VideoCapture(dev)
        if not cap.isOpened():
            cap = cv2.VideoCapture(dev)
        if not cap.isOpened():
            LOGGER.warning("Unable to open UVC device %r; capture idle", self._device)
            return

        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._height)
        cap.set(cv2.CAP_PROP_FPS, self._fps)

        interval = 1.0 / max(1.0, self._fps)
        last_ts = time.monotonic()
        ema_fps = self._fps
        try:
            while self._running:
                t0 = time.perf_counter()
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.05)
                    continue
                enc_ok, buf = cv2.imencode(".jpg", frame, encode_params)
                if not enc_ok:
                    continue
                now = time.monotonic()
                dt = max(1e-3, now - last_ts)
                last_ts = now
                ema_fps = 0.8 * ema_fps + 0.2 * (1.0 / dt)
                h, w = frame.shape[:2]
                captured = CapturedFrame(
                    frame_bgr=frame,
                    jpeg_bytes=buf.tobytes(),
                    width=int(w),
                    height=int(h),
                    captured_at=time.time(),
                    camera_id=self._camera_id,
                    fps=round(ema_fps, 1),
                )
                with self._lock:
                    self._latest = captured
                elapsed = time.perf_counter() - t0
                if elapsed < interval:
                    time.sleep(interval - elapsed)
        finally:
            cap.release()


class ZmqFrameSource:
    """ZMQ PULL frame ingress on ``cv.frames`` with drain-newest freshness (§2.2)."""

    def __init__(self, *, endpoint: str, camera_id: str = "cam0") -> None:
        self._endpoint = endpoint
        self._camera_id = camera_id
        self._ctx = zmq.Context.instance()
        self._sock: zmq.Socket | None = None
        self._last_ts = time.monotonic()
        self._ema_fps = 15.0

    def start(self) -> None:
        if self._sock is not None:
            return
        if self._endpoint.startswith("ipc://"):
            Path(self._endpoint[len("ipc://") :]).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        sock = self._ctx.socket(zmq.PULL)
        sock.setsockopt(zmq.LINGER, 0)
        sock.setsockopt(zmq.RCVHWM, 2)
        sock.bind(self._endpoint)
        self._sock = sock

    def stop(self) -> None:
        if self._sock is not None:
            self._sock.close(linger=0)
            self._sock = None

    def poll_latest(self) -> CapturedFrame | None:
        if self._sock is None:
            return None
        pair = drain_newest_multipart(self._sock)
        if pair is None:
            return None
        meta, jpeg_bytes = pair
        import cv2

        arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None:
            return None
        now = time.monotonic()
        dt = max(1e-3, now - self._last_ts)
        self._last_ts = now
        self._ema_fps = 0.8 * self._ema_fps + 0.2 * (1.0 / dt)
        h, w = frame.shape[:2]
        return CapturedFrame(
            frame_bgr=frame,
            jpeg_bytes=jpeg_bytes,
            width=int(w),
            height=int(h),
            captured_at=float(meta.get("ts") or time.time()),
            camera_id=str(meta.get("camera_id") or self._camera_id),
            fps=round(self._ema_fps, 1),
        )
