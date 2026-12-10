"""WebSocket fan-out hub.

Each connected client gets a bounded queue drained by its own sender task, so a
slow browser tab can never stall ingestion.  When a client queue is full the
oldest message is dropped (telemetry is superseded by newer frames anyway).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import WebSocket
from pydantic import BaseModel

from .schemas import WsMessage

LOGGER = logging.getLogger("eaa.hmi.hub")


def _encode(message: WsMessage) -> str:
    return message.model_dump_json()


class _Client:
    __slots__ = ("socket", "queue", "task")

    def __init__(self, socket: WebSocket, queue_size: int) -> None:
        self.socket = socket
        self.queue: asyncio.Queue[str | bytes] = asyncio.Queue(maxsize=queue_size)
        self.task: asyncio.Task[None] | None = None

    def offer(self, message: str | bytes) -> None:
        if self.queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
        self.queue.put_nowait(message)


class WebSocketHub:
    def __init__(self, queue_size: int = 512) -> None:
        self._queue_size = queue_size
        self._clients: set[_Client] = set()

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def serve(
        self,
        socket: WebSocket,
        initial: WsMessage,
        *,
        guard: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        """Accept *socket*, send *initial*, then stream broadcasts until disconnect.

        When *guard* is supplied it is re-checked at most every 30 seconds (and
        on keepalive traffic); a false result closes the socket with code 4401.
        This bounds how long an expired/revoked session can keep receiving live
        data over an already-open WebSocket.
        """
        await socket.accept()
        client = _Client(socket, self._queue_size)
        client.offer(_encode(initial))
        self._clients.add(client)
        client.task = asyncio.create_task(self._sender(client), name="hmi-ws-sender")
        LOGGER.info("WebSocket client connected (%d active)", len(self._clients))
        recv_task = asyncio.create_task(socket.receive_text())
        last_guard = time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({recv_task}, timeout=30.0)
                if done:
                    # Client -> server traffic is limited to keepalive pings.
                    text = recv_task.result()
                    recv_task = asyncio.create_task(socket.receive_text())
                    if text == "ping":
                        client.offer(json.dumps({"type": "pong", "data": None}))
                if guard is not None and time.monotonic() - last_guard >= 30.0:
                    last_guard = time.monotonic()
                    try:
                        allowed = await guard()
                    except Exception:
                        LOGGER.exception("WebSocket auth guard failed; closing client")
                        allowed = False
                    if not allowed:
                        with contextlib.suppress(Exception):
                            await socket.close(code=4401)
                        break
        except Exception:
            pass
        finally:
            recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recv_task
            self._clients.discard(client)
            if client.task is not None:
                client.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await client.task
            LOGGER.info("WebSocket client disconnected (%d active)", len(self._clients))

    async def _sender(self, client: _Client) -> None:
        try:
            while True:
                message = await client.queue.get()
                if isinstance(message, bytes):
                    await client.socket.send_bytes(message)
                else:
                    await client.socket.send_text(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.debug("WebSocket send failed; closing client", exc_info=True)
            with contextlib.suppress(Exception):
                await client.socket.close()

    def broadcast(self, msg_type: str, data: Any) -> None:
        if not self._clients:
            return
        if isinstance(data, BaseModel):
            data = data.model_dump(mode="json")
        text = _encode(WsMessage(type=msg_type, data=data))
        for client in tuple(self._clients):
            client.offer(text)

    def broadcast_bytes(self, data: bytes) -> None:
        for client in tuple(self._clients):
            client.offer(data)

    async def close(self) -> None:
        for client in tuple(self._clients):
            with contextlib.suppress(Exception):
                await client.socket.close()
            if client.task is not None:
                client.task.cancel()
        self._clients.clear()
