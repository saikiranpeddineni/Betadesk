// Reconnecting WebSocket client with exponential backoff.

import { useStore } from "./store";
import type { WsMessage } from "./types";

let socket: WebSocket | null = null;
let attempts = 0;
let closedByApp = false;
let lastInboundAt = 0;
let reconnectTimer: number | undefined;

function wsUrl(): string {
  const proto = window.location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${window.location.host}/ws`;
}

export function connectWebSocket(): void {
  closedByApp = false;
  open();
}

function open(): void {
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return;
  }
  socket = new WebSocket(wsUrl());

  socket.onopen = () => {
    attempts = 0;
    lastInboundAt = Date.now();
    useStore.getState().setConnected(true);
  };

  socket.onmessage = (event) => {
    lastInboundAt = Date.now();
    if (event.data === "pong") return; // keepalive reply, not JSON
    try {
      const msg = JSON.parse(event.data) as WsMessage;
      useStore.getState().applyMessage(msg);
    } catch {
      /* ignore malformed frames */
    }
  };

  socket.onclose = () => {
    useStore.getState().setConnected(false);
    socket = null;
    if (!closedByApp) {
      const delay = Math.min(15000, 500 * 2 ** attempts);
      attempts += 1;
      window.clearTimeout(reconnectTimer);
      reconnectTimer = window.setTimeout(open, delay);
    }
  };

  socket.onerror = () => {
    socket?.close();
  };
}

export function disconnectWebSocket(): void {
  closedByApp = true;
  window.clearTimeout(reconnectTimer);
  socket?.close();
  socket = null;
}

// Keepalive ping + half-open detection: a socket that looks OPEN but has
// delivered nothing (not even a pong) for 120s is dead (NAT/proxy drop);
// force a reconnect so the dashboard resyncs via bootstrap instead of
// silently freezing on stale data.
window.setInterval(() => {
  if (socket?.readyState === WebSocket.OPEN) {
    if (lastInboundAt && Date.now() - lastInboundAt > 120_000) {
      socket.close();
      return;
    }
    socket.send("ping");
  }
}, 25000);
