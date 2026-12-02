"""camera_feeder.py — Lightweight V4L2 camera -> ZeroMQ cv_frame.pull publisher.

Captures frames from ``/dev/video0`` (or any OpenCV VideoCapture source) and
pushes ``[meta_json, jpeg_bytes]`` non-blockingly to ``orchestrator`` so
``hmi-web`` renders the live MJPEG stream at ``/api/camera/stream.mjpg``.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path

import cv2
import zmq

from constants.zmq_topics import HmiEndpoints


def _parse_device(raw: str) -> int | str:
    return int(raw) if raw.isdigit() else raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stream /dev/video0 to orchestrator -> HMI.")
    parser.add_argument("--device", default="/dev/video0", help="Video device path or index")
    parser.add_argument("--camera-id", default="cam0", help="Camera ID reported in FrameMeta")
    parser.add_argument("--width", type=int, default=640, help="Capture width")
    parser.add_argument("--height", type=int, default=480, help="Capture height")
    parser.add_argument("--fps", type=float, default=15.0, help="Target publish FPS")
    parser.add_argument("--quality", type=int, default=80, help="JPEG quality (1-100)")
    parser.add_argument("--ipc-dir", default=None, help="ZeroMQ IPC directory (default: EAA_IPC_DIR)")
    args = parser.parse_args(argv)

    endpoint = HmiEndpoints.default(args.ipc_dir).cv_frame_pull
    if endpoint.startswith("ipc://"):
        Path(endpoint[len("ipc://") :]).parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    dev = _parse_device(args.device)
    cap = cv2.VideoCapture(dev, cv2.CAP_V4L2) if isinstance(dev, str) else cv2.VideoCapture(dev)
    if not cap.isOpened():
        cap = cv2.VideoCapture(dev)
    if not cap.isOpened():
        print(f"[camera_feeder] ERROR: Unable to open video device {args.device!r}", file=sys.stderr)
        return 1

    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
    cap.set(cv2.CAP_PROP_FPS, args.fps)

    ctx = zmq.Context()
    sock = ctx.socket(zmq.PUSH)
    sock.setsockopt(zmq.SNDHWM, 2)
    sock.setsockopt(zmq.LINGER, 0)
    sock.connect(endpoint)

    running = True

    def _stop(*_: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    interval = 1.0 / max(1.0, args.fps)
    encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), max(10, min(100, args.quality))]
    print(f"[camera_feeder] Streaming {args.device} -> {endpoint} ({args.width}x{args.height} @ {args.fps:.0f} FPS)")

    last_ts = time.monotonic()
    ema_fps = args.fps
    try:
        while running:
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
            latency_ms = (time.perf_counter() - t0) * 1000.0
            h, w = frame.shape[:2]

            meta = json.dumps(
                {
                    "ts": time.time(),
                    "camera_id": args.camera_id,
                    "width": int(w),
                    "height": int(h),
                    "fps": round(ema_fps, 1),
                    "latency_ms": round(latency_ms, 1),
                },
                separators=(",", ":"),
            ).encode("utf-8")

            try:
                sock.send_multipart([meta, buf.tobytes()], flags=zmq.NOBLOCK)
            except zmq.Again:
                pass

            elapsed = time.perf_counter() - t0
            if elapsed < interval:
                time.sleep(interval - elapsed)
    finally:
        cap.release()
        sock.close(linger=0)
        ctx.term()
        print("[camera_feeder] Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
