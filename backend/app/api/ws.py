"""WebSocket event hub.

Fans engine events out to every connected dashboard. `publish` is safe to
call from the engine loop or worker threads; messages are JSON envelopes:
{"type": "...", "data": ...}.

Ordering/backpressure: broadcasts are serialized through one lock so every
client observes messages in publish order, and the number of in-flight
broadcast tasks is bounded -- beyond the bound, messages are dropped and
logged rather than queueing unboundedly behind a slow client.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder

from app.core.logging import applog

MAX_PENDING_BROADCASTS = 64


class EventHub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._broadcast_lock = asyncio.Lock()
        self._pending: set[asyncio.Task] = set()
        self._warned_no_loop = False
        self.closed = False

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._warned_no_loop = False

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def publish(self, msg_type: str, data: Any) -> None:
        """Fire-and-forget broadcast; callable from any thread."""
        if self.closed:
            return
        if self._loop is None or self._loop.is_closed():
            if not self._warned_no_loop:
                self._warned_no_loop = True
                applog.warning(
                    "ws", f"publish({msg_type!r}) before event loop is set; "
                          "message dropped (further drops not logged)")
            return
        if not self._clients:
            return
        message = {"type": msg_type, "data": data}
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._schedule(message)
        else:
            self._loop.call_soon_threadsafe(lambda: self._schedule(message))

    def _schedule(self, message: dict) -> None:
        if len(self._pending) >= MAX_PENDING_BROADCASTS:
            # =============================================================================
            # [MODIFIED 2026-12-15]: Prevent Infinite Recursion on Log Broadcast Drops
            # ORIGINAL INTENT: Warn via applog whenever broadcast backlog reaches 64.
            # REASON FOR CHANGE: applog.warning emits a 'log' event back into publish(),
            # re-entering _schedule while backlog is full and causing RecursionError /
            # "--- Logging error ---" floods.
            # SAFE ROLLBACK: Original unconditional applog.warning preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # applog.warning(
            #     "ws", f"broadcast backlog full ({MAX_PENDING_BROADCASTS}); "
            #           f"dropping {message.get('type')!r} message")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if message.get("type") != "log":
                import time as _t
                now_m = _t.monotonic()
                if now_m - getattr(self, "_last_backlog_warn", 0.0) >= 30.0:
                    self._last_backlog_warn = now_m
                    applog.warning(
                        "ws", f"broadcast backlog full ({MAX_PENDING_BROADCASTS}); "
                              f"dropping {message.get('type')!r} message")
            # =============================================================================
            return
        task = self._loop.create_task(self.broadcast(message))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def broadcast(self, message: dict) -> None:
        if not self._clients:
            return
        try:
            payload = json.dumps(jsonable_encoder(message), default=str)
        except Exception as exc:  # noqa: BLE001 - encoder failure must be visible
            applog.error("ws", f"broadcast encode failed for "
                               f"{message.get('type')!r}: {exc}")
            return

        async def _send(ws: WebSocket) -> None:
            try:
                await asyncio.wait_for(ws.send_text(payload), timeout=2.0)
            except Exception:  # noqa: BLE001
                self._clients.discard(ws)

        # Serialized: per-client message order == publish order. Sends to
        # different clients still run concurrently within one broadcast.
        async with self._broadcast_lock:
            await asyncio.gather(*[_send(ws) for ws in list(self._clients)])

    async def handle(self, ws: WebSocket, bootstrap: dict) -> None:
        await ws.accept()
        try:
            payload = json.dumps(
                jsonable_encoder({"type": "bootstrap", "data": bootstrap}),
                default=str)
            await ws.send_text(payload)
        except Exception as exc:  # noqa: BLE001
            # Bootstrap failed: do not register a half-initialized client.
            applog.warning("ws", f"bootstrap send failed, closing client: {exc}")
            try:
                await ws.close(code=1011)
            except Exception:  # noqa: BLE001
                pass
            return
        self._clients.add(ws)
        applog.debug("ws", f"client connected ({len(self._clients)} total)")
        try:
            while True:
                _msg = await ws.receive_text()  # keepalive pings from the client
                if _msg == "ping":
                    await ws.send_text("pong")
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._clients.discard(ws)
            applog.debug("ws", f"client disconnected ({len(self._clients)} total)")

    async def close_all(self) -> None:
        """Close every client (app shutdown); hub refuses further publishes."""
        self.closed = True
        clients = list(self._clients)
        self._clients.clear()
        for task in list(self._pending):
            task.cancel()
        self._pending.clear()
        for ws in clients:
            try:
                await ws.close(code=1001)
            except Exception:  # noqa: BLE001
                pass
