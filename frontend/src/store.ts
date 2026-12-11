// Global app state (zustand) — fed by the WebSocket stream + REST bootstrap.

import { create } from "zustand";
import type {
  Account,
  Bar,
  Bootstrap,
  Insight,
  LogRow,
  Metrics,
  OrderRow,
  PremarketBriefing,
  PositionRow,
  QuoteRow,
  Status,
  StrategyInfo,
  TradeRow,
  WsMessage,
} from "./types";

const MAX_LOGS = 400;

const INSIGHT_SEVERITIES = new Set(["info", "success", "warning", "danger", "error"]);

/** Drop malformed insight payloads instead of crashing the panel render. */
export function isValidInsight(v: unknown): v is Insight {
  if (!v || typeof v !== "object") return false;
  const i = v as Record<string, unknown>;
  return (
    typeof i.id === "string" && typeof i.ts === "string" &&
    typeof i.title === "string" && typeof i.detail === "string" &&
    typeof i.severity === "string" && INSIGHT_SEVERITIES.has(i.severity)
  );
}

let toastTimer: number | undefined;
const MAX_INSIGHTS = 60;
// =============================================================================
// [MODIFIED 2026-11-02]: Increase client trade history capacity for pagination
// ORIGINAL INTENT: MAX_TRADES = 300 limited in-memory trades.
// REASON FOR CHANGE: Support paging through up to 1000 historical trades.
// -----------------------------------------------------------------------------
// [PREVIOUS CODE - PRESERVED]:
// const MAX_TRADES = 300;
// -----------------------------------------------------------------------------
// [NEW CODE]:
const MAX_TRADES = 1000;
// =============================================================================

interface AppState {
  connected: boolean;
  status: Status | null;
  account: Account | null;
  quotes: QuoteRow[];
  positions: PositionRow[];
  orders: OrderRow[];
  trades: TradeRow[];
  logs: LogRow[];
  insights: Insight[];
  metrics: Metrics | null;
  strategies: StrategyInfo[];
  selectedSymbol: string;
  liveBar: { symbol: string; bar: Bar } | null;
  backtestProgress: number | null;
  premarketBriefing: PremarketBriefing | null;
  toast: { kind: "info" | "error"; text: string } | null;

  setConnected(v: boolean): void;
  applyMessage(msg: WsMessage): void;
  applyBootstrap(b: Bootstrap): void;
  selectSymbol(symbol: string): void;
  setStatus(s: Status): void;
  setStrategies(s: StrategyInfo[]): void;
  setTrades(t: TradeRow[]): void;
  setPositions(p: PositionRow[]): void;
  setOrders(o: OrderRow[]): void;
  showToast(kind: "info" | "error", text: string): void;
  clearToast(): void;
}

export const useStore = create<AppState>((set, get) => ({
  connected: false,
  status: null,
  account: null,
  quotes: [],
  positions: [],
  orders: [],
  trades: [],
  logs: [],
  insights: [],
  metrics: null,
  strategies: [],
  selectedSymbol: "SPY",
  liveBar: null,
  backtestProgress: null,
  premarketBriefing: null,
  toast: null,

  setConnected: (v) => set({ connected: v }),

  applyBootstrap: (b) => {
    const sel = get().selectedSymbol;
    const prevWatchlist = get().status?.watchlist ?? [];
    const watchlist = b.status?.watchlist ?? [];
    // Re-anchor only if the selected symbol was on the watchlist and was
    // removed from it; a symbol picked from positions/trades (never on
    // the watchlist) must not be yanked away on every bootstrap/status.
    const reanchor =
      prevWatchlist.includes(sel) && watchlist.length > 0 && !watchlist.includes(sel);
    set({
      status: b.status,
      quotes: b.quotes ?? get().quotes,
      orders: b.orders ?? get().orders,
      insights: (b.insights ?? []).filter(isValidInsight).slice(-MAX_INSIGHTS).reverse(),
      logs: (b.logs ?? []).slice(-MAX_LOGS).reverse(),
      metrics: b.metrics ?? get().metrics,
      // Bootstrap may omit positions/account (broker not ready); keep the
      // REST-fetched values instead of wiping them (bootstrap race).
      positions: b.positions ?? get().positions,
      account: b.account ?? get().account,
      premarketBriefing: b.status?.premarket_briefing ?? get().premarketBriefing,
      selectedSymbol: reanchor ? watchlist[0] : sel,
    });
  },

  applyMessage: (msg) => {
    switch (msg.type) {
      case "bootstrap":
        get().applyBootstrap(msg.data);
        break;
      // =============================================================================
      // [MODIFIED 2026-11-02]: Re-anchor selectedSymbol if removed from watchlist on status update
      // ORIGINAL INTENT: status only replaced status object, leaving selectedSymbol orphaned if purged.
      // REASON FOR CHANGE: Keep chart and manual order form focused on active watchlist tickers.
      // SAFE ROLLBACK: Previous case statement preserved below.
      // -----------------------------------------------------------------------------
      // [PREVIOUS CODE - PRESERVED]:
      // case "status":
      //   set({ status: msg.data });
      //   break;
      // -----------------------------------------------------------------------------
      // [NEW CODE]:
      case "status": {
        const curSel = get().selectedSymbol;
        const prevWl = get().status?.watchlist ?? [];
        const wl = msg.data.watchlist ?? [];
        const briefing = msg.data.premarket_briefing ?? get().premarketBriefing;
        if (prevWl.includes(curSel) && wl.length > 0 && !wl.includes(curSel)) {
          set({ status: msg.data, selectedSymbol: wl[0], premarketBriefing: briefing });
        } else {
          set({ status: msg.data, premarketBriefing: briefing });
        }
        break;
      }
      // =============================================================================
      case "account":
        set({ account: msg.data });
        break;
      case "quotes":
        set({ quotes: msg.data });
        break;
      case "positions":
        set({ positions: msg.data });
        break;
      case "orders":
        set({ orders: msg.data });
        break;
      case "trade": {
        const rest = get().trades.filter((t) => t.id !== msg.data.id);
        set({ trades: [msg.data, ...rest].slice(0, MAX_TRADES) });
        break;
      }
      case "log":
        set({ logs: [msg.data, ...get().logs].slice(0, MAX_LOGS) });
        break;
      case "insight":
        if (isValidInsight(msg.data)) {
          set({ insights: [msg.data, ...get().insights].slice(0, MAX_INSIGHTS) });
        }
        break;
      case "premarket_briefing":
        set({ premarketBriefing: msg.data });
        break;
      case "bar":
        set({ liveBar: msg.data });
        break;
      case "metrics":
        set({ metrics: msg.data });
        break;
      case "backtest_progress": {
        const p = msg.data.progress;
        if (p < 0) {
          // Backend signals failure with progress=-1 (+error); the old
          // code rendered a negative-width bar forever with no message.
          set({ backtestProgress: null });
          get().showToast("error", msg.data.error || "Backtest failed");
        } else {
          set({ backtestProgress: p >= 1 ? null : p });
        }
        break;
      }
    }
  },

  selectSymbol: (symbol) => set({ selectedSymbol: symbol }),
  setStatus: (s) => {
    // Drop stale REST responses that land after a newer WS status
    // (bootstrap race); tick is monotonic within a run, and a state/mode
    // change always wins so restarts (tick reset) still apply.
    const cur = get().status;
    if (cur && s.state === cur.state && s.mode === cur.mode && s.tick < cur.tick) return;
    set({ status: s, premarketBriefing: s.premarket_briefing ?? get().premarketBriefing });
  },
  setStrategies: (s) => set({ strategies: s }),
  setTrades: (t) => {
    const seen = new Set<string>();
    set({ trades: t.filter((x) => !seen.has(x.id) && seen.add(x.id)).slice(0, MAX_TRADES) });
  },
  setPositions: (p) => set({ positions: p }),
  setOrders: (o) => set({ orders: o }),
  showToast: (kind, text) => {
    set({ toast: { kind, text } });
    // Reset the timer on every toast: identical repeat text previously
    // inherited the first toast's deadline and vanished early.
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => set({ toast: null }), 4000);
  },
  clearToast: () => {
    window.clearTimeout(toastTimer);
    set({ toast: null });
  },
}));
