// REST client — same-origin in production, proxied in dev.

import type {
  BacktestResult,
  BacktestSummary,
  Bar,
  GeminiStatus,
  Insight,
  LogRow,
  Metrics,
  ModelInfo,
  OrderRow,
  PositionRow,
  RiskConfig,
  Status,
  StrategyInfo,
  TradeRow,
} from "./types";

function formatDetail(detail: unknown): string {
  // FastAPI 422: detail is [{loc: ["body", field], msg, type}, ...].
  // Stringifying it raw (or [object Object]) hid which field was wrong.
  if (Array.isArray(detail)) {
    return detail
      .map((d) => {
        if (d && typeof d === "object") {
          const loc = Array.isArray((d as { loc?: unknown }).loc)
            ? ((d as { loc: unknown[] }).loc.filter((x) => x !== "body").join("."))
            : "";
          const msg = (d as { msg?: unknown }).msg;
          return loc ? `${loc}: ${String(msg ?? "invalid")}` : String(msg ?? JSON.stringify(d));
        }
        return String(d);
      })
      .join("; ");
  }
  if (detail && typeof detail === "object") return JSON.stringify(detail);
  return String(detail);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body != null && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = formatDetail(body.detail ?? body);
    } catch {
      /* keep statusText */
    }
    throw new Error(detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  status: () => request<Status>("/api/status"),
  startEngine: (mode: string, confirm = "") =>
    request<Status>("/api/engine/start", { method: "POST", body: JSON.stringify({ mode, confirm }) }),
  stopEngine: (flatten: boolean | null = null) =>
    request<Status>("/api/engine/stop", { method: "POST", body: JSON.stringify({ flatten }) }),
  resetHalt: () => request<Status>("/api/engine/reset-halt", { method: "POST" }),

  watchlist: () => request<{ symbols: string[]; pinned_symbols?: string[] }>("/api/watchlist"),
  setWatchlist: (symbols: string[]) =>
    request<{ symbols: string[] }>("/api/watchlist", { method: "PUT", body: JSON.stringify({ symbols }) }),
  togglePin: (symbol: string, pinned: boolean) =>
    request<{ symbol: string; pinned: boolean; pinned_symbols: string[] }>("/api/watchlist/pin", {
      method: "POST",
      body: JSON.stringify({ symbol, pinned }),
    }),
  purgeWatchlist: () => request<{ purged: string[]; remaining: string[] }>("/api/watchlist/purge", { method: "POST" }),

  bars: (symbol: string, timeframe = "1Min", limit = 500) =>
    request<{ symbol: string; timeframe: string; bars: Bar[] }>(
      `/api/bars?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}&limit=${limit}`,
    ),

  positions: () => request<PositionRow[]>("/api/positions"),
  closePosition: (symbol: string) =>
    request<OrderRow>(`/api/positions/${encodeURIComponent(symbol)}/close`, { method: "POST" }),
  flatten: () => request<{ ok: boolean }>("/api/flatten", { method: "POST" }),

  orders: (limit = 200) => request<OrderRow[]>(`/api/orders?limit=${limit}`),
  submitOrder: (payload: {
    symbol: string;
    side: "buy" | "sell";
    qty: number;
    order_type?: "market" | "limit";
    limit_price?: number | null;
  }) => request<OrderRow>("/api/orders", { method: "POST", body: JSON.stringify(payload) }),

  trades: (limit = 1000) => request<TradeRow[]>(`/api/trades?limit=${limit}`),
  logs: (limit = 200) => request<LogRow[]>(`/api/logs?limit=${limit}`),
  insights: () => request<Insight[]>("/api/insights"),
  metrics: () => request<Metrics>("/api/metrics"),

  updateRisk: (partial: Partial<RiskConfig>) =>
    request<RiskConfig>("/api/settings/risk", { method: "PUT", body: JSON.stringify(partial) }),

  strategies: () => request<StrategyInfo[]>("/api/strategies"),
  updateStrategy: (name: string, body: { enabled?: boolean; params?: Record<string, unknown> }) =>
    request<StrategyInfo>(`/api/strategies/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  modelInfo: () => request<ModelInfo>("/api/ai/model"),
  trainModel: (symbols: string[] | null, days: number) =>
    request<ModelInfo>("/api/ai/train", { method: "POST", body: JSON.stringify({ symbols, days }) }),

  runBacktest: (body: {
    symbols: string[];
    days?: number | null;
    start_date?: string | null;
    end_date?: string | null;
    starting_cash?: number;
    use_ml_gate?: boolean;
    disable_scanner?: boolean;
  }) => request<BacktestResult>("/api/backtest", { method: "POST", body: JSON.stringify(body) }),
  backtests: () => request<BacktestSummary[]>("/api/backtests"),
  backtest: (id: string) => request<BacktestResult>(`/api/backtests/${encodeURIComponent(id)}`),

  geminiSettings: () => request<GeminiStatus>("/api/settings/gemini"),
  updateGeminiSettings: (body: { enabled?: boolean; model?: string; api_key?: string }) =>
    request<GeminiStatus>("/api/settings/gemini", { method: "PUT", body: JSON.stringify(body) }),
};
