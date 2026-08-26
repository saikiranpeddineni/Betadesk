"""WebSocket event hub.

Fans engine events out to every connected dashboard. `publish` is safe to
call from the engine loop or worker threads; messages are JSON envelopes:
{"type": "...", "data": ...}.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder

from app.core.logging import applog


class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def publish(self, msg_type: str, data: Any) -> None:
        """Fire-and-forget broadcast; callable from any thread."""
        if self._loop is None or self._loop.is_closed() or not self._clients:
            return
        message = {"type": msg_type, "data": data}
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._loop.create_task(self.broadcast(message))
        else:
            self._loop.call_soon_threadsafe(lambda: self._loop.create_task(self.broadcast(message)))

    async def broadcast(self, message: dict) -> None:
        if not self._clients:
            return
        payload = json.dumps(jsonable_encoder(message), default=str)

        async def _send(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_text(payload), timeout=2.0)
            except Exception:  # noqa: BLE001
                self._clients.discard(ws)

        # Concurrent sends so one slow client can't stall the rest (head-of-line).
        await asyncio.gather(*[_send(ws) for ws in list(self._clients)])

    async def handle(self, ws: WebSocket, bootstrap: dict) -> None:
        await ws.accept()
        with contextlib.suppress(Exception):
            await ws.send_text(json.dumps(jsonable_encoder({"type": "bootstrap", "data": bootstrap}), default=str))
        self._clients.add(ws)
        applog.debug("ws", f"client connected ({len(self._clients)} total)")
        try:
            while True:
                await ws.receive_text()  # keepalive pings from the client
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._clients.discard(ws)
            applog.debug("ws", f"client disconnected ({len(self._clients)} total)")
