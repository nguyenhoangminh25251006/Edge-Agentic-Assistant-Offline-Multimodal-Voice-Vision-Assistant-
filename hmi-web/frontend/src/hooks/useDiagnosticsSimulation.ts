import { useEffect, useRef, useState } from "react";
import type { DiagnosticsSimulationPayload } from "../api/types";

export type SimulationSocketStatus = "connecting" | "open" | "closed";

function telemetryWsUrl(): string {
  const protocol = window.location.protocol === "https:" ? "wss" : "ws";
  return `${protocol}://${window.location.host}/ws/telemetry`;
}

export function useDiagnosticsSimulation() {
  const [payload, setPayload] = useState<DiagnosticsSimulationPayload | null>(null);
  const [status, setStatus] = useState<SimulationSocketStatus>("connecting");
  const socketRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    let disposed = false;
    let retry = 0;
    let reconnectTimer: number | undefined;
    let socket: WebSocket | null = null;

    const connect = () => {
      if (disposed) return;
      setStatus("connecting");
      socket = new WebSocket(telemetryWsUrl());
      socketRef.current = socket;
      socket.onopen = () => {
        retry = 0;
        setStatus("open");
      };
      socket.onmessage = (event) => {
        try {
          const nextPayload = JSON.parse(event.data) as DiagnosticsSimulationPayload;
          setPayload(nextPayload);
        } catch {
          // Ignore malformed simulation frames and keep the last valid sample.
        }
      };
      socket.onclose = (event) => {
        if (socketRef.current === socket) socketRef.current = null;
        if (disposed) return;
        if (event.code === 4401 || event.code === 4403) {
          window.dispatchEvent(new Event("hmi:unauthorized"));
          return;
        }
        setStatus("closed");
        reconnectTimer = window.setTimeout(connect, Math.min(10000, 500 * 2 ** retry++));
      };
      socket.onerror = () => socket?.close();
    };

    connect();
    return () => {
      disposed = true;
      window.clearTimeout(reconnectTimer);
      socketRef.current = null;
      socket?.close();
    };
  }, []);

  return { payload, status };
}