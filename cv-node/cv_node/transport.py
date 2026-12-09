"""transport.py — ZeroMQ PUB (cv.pub), REP (cv.rpc), and PUSH (cv_frame.pull)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import zmq

from cv_node.config import CvEndpoints

LOGGER = logging.getLogger(__name__)


def _ensure_ipc_dir(endpoint: str) -> None:
    if endpoint.startswith("ipc://"):
        Path(endpoint[len("ipc://") :]).parent.mkdir(parents=True, exist_ok=True, mode=0o700)


class CvTransport:
    """Owns ZMQ sockets for cv-node: PUB (cv.pub), REP (cv.rpc), PUSH (cv_frame.pull)."""

    def __init__(self, endpoints: CvEndpoints, *, preview_enabled: bool = True) -> None:
        self._endpoints = endpoints
        self._preview_enabled = preview_enabled
        self._ctx = zmq.Context.instance()
        self._pub: zmq.Socket | None = None
        self._rpc: zmq.Socket | None = None
        self._preview_push: zmq.Socket | None = None

    def start(self) -> None:
        if self._pub is not None:
            return
        _ensure_ipc_dir(self._endpoints.cv_pub)
        _ensure_ipc_dir(self._endpoints.cv_rpc)

        pub = self._ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.LINGER, 0)
        pub.setsockopt(zmq.SNDHWM, 64)
        pub.bind(self._endpoints.cv_pub)
        self._pub = pub

        rpc = self._ctx.socket(zmq.REP)
        rpc.setsockopt(zmq.LINGER, 0)
        rpc.setsockopt(zmq.RCVTIMEO, 20)
        rpc.bind(self._endpoints.cv_rpc)
        self._rpc = rpc

        if self._preview_enabled and self._endpoints.cv_frame_pull:
            _ensure_ipc_dir(self._endpoints.cv_frame_pull)
            push = self._ctx.socket(zmq.PUSH)
            push.setsockopt(zmq.LINGER, 0)
            push.setsockopt(zmq.SNDHWM, 2)
            push.connect(self._endpoints.cv_frame_pull)
            self._preview_push = push

    def stop(self) -> None:
        for sock in (self._pub, self._rpc, self._preview_push):
            if sock is not None:
                sock.close(linger=0)
        self._pub = None
        self._rpc = None
        self._preview_push = None

    def publish_event(self, topic: str, payload: dict[str, Any]) -> None:
        if self._pub is None:
            return
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._pub.send_multipart([topic.encode("utf-8"), body])

    def publish_preview(self, meta: dict[str, Any], jpeg_bytes: bytes) -> None:
        if self._preview_push is None or not jpeg_bytes:
            return
        meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
        try:
            self._preview_push.send_multipart([meta_bytes, jpeg_bytes], flags=zmq.NOBLOCK)
        except zmq.Again:
            pass

    def poll_rpc(self) -> dict[str, Any] | None:
        if self._rpc is None:
            return None
        try:
            raw = self._rpc.recv()
        except zmq.Again:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else None
        except (UnicodeDecodeError, ValueError):
            self.send_rpc_reply({"ok": False, "error": "BAD_ARG"})
            return None

    def send_rpc_reply(self, reply: dict[str, Any]) -> None:
        if self._rpc is None:
            return
        self._rpc.send(json.dumps(reply, separators=(",", ":")).encode("utf-8"))
