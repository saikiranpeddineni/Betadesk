import { useEffect, useState } from "react";
import { api } from "../api";
import { fmtMoney0, fmtPct, fmtSigned, pnlClass } from "../format";
import { useStore } from "../store";
import { Modal } from "./Modal";

export function TopBar(props: { onBacktest: () => void; onSettings: () => void }) {
  const status = useStore((s) => s.status);
  const account = useStore((s) => s.account);
  const positions = useStore((s) => s.positions);
  const openPositionPnl = positions.reduce((sum, position) => sum + position.unrealized_pnl, 0);
  const metrics = useStore((s) => s.metrics);
  const stats = metrics?.stats as Record<string, number | null> | undefined;
  const connected = useStore((s) => s.connected);
  const showToast = useStore((s) => s.showToast);
  const [mode, setMode] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [liveConfirm, setLiveConfirm] = useState(false);
  const [confirmText, setConfirmText] = useState("");

  const running = status?.state === "running";
  // While running, the engine's actual mode wins; a stale local selection
  // must not disagree with reality. Clear the override once running so a
  // later stop re-syncs to the engine-reported mode.
  const currentMode = running ? (status?.mode ?? "demo") : (mode ?? status?.mode ?? "demo");
  const market = status?.market;
  useEffect(() => {
    if (running) setMode(null);
  }, [running]);

  async function refetchSessionData() {
    // Start/stop changes strategies/trades/positions server-side; the WS
    // stream does not replay them, so resync explicitly.
    const store = useStore.getState();
    await Promise.allSettled([
      api.strategies().then((s) => store.setStrategies(s)),
      api.trades(1000).then((t) => store.setTrades(t)),
      api.positions().then((p) => store.setPositions(p)),
      api.orders().then((o) => store.setOrders(o)),
    ]);
  }

  async function start(confirm = "") {
    setBusy(true);
    try {
      const s = await api.startEngine(currentMode, confirm);
      useStore.getState().setStatus(s);
      await refetchSessionData();
      showToast("info", `Engine started (${currentMode} mode)`);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setBusy(false);
      setLiveConfirm(false);
      setConfirmText("");
    }
  }

  async function onStartStop() {
    if (running) {
      setBusy(true);
      try {
        const s = await api.stopEngine();
        useStore.getState().setStatus(s);
        await refetchSessionData();
        showToast("info", "Engine stopped");
      } catch (e) {
        showToast("error", (e as Error).message);
      } finally {
        setBusy(false);
      }
      return;
    }
    if (currentMode === "live") {
      setLiveConfirm(true);
      return;
    }
    await start();
  }

  return (
    <header className="topbar">
      <div className="brand">
        <span className="bolt">⚡</span> AlphaDesk
      </div>
      <span className={`badge ${status?.mode ?? "demo"}`}>{status?.mode ?? "demo"}</span>
      <span className="market-dot">
        <span className={`dot ${market?.is_open ? "open" : ""}`} />
        {market?.always_open ? "Demo market" : market?.is_open ? "Market open" : "Market closed"}
        {market?.is_open && market.minutes_to_close != null && !market.always_open && (
          <span className="faint num"> · {Math.floor(market.minutes_to_close)}m to close</span>
        )}
      </span>
      <span className="market-dot" title={connected ? "Live stream connected" : "Stream disconnected — reconnecting"}>
        <span className={`dot ${connected ? "connected" : "disconnected"}`} />
        {connected ? "Stream" : "Reconnecting…"}
      </span>
      <span
        className="market-dot"
        title={
          status?.gemini?.enabled
            ? status.gemini.has_key
              ? `Gemini AI Agent Council: Active Live LLM (${status.gemini.model})`
              : "Gemini AI Agent Council: Active (Deterministic Local Quant Council - No API Key Set)"
            : "Gemini AI Agent Council: Inactive / Disabled"
        }
      >
        <span
          className={`dot ${
            status?.gemini?.enabled
              ? status.gemini.has_key
                ? "gemini-live"
                : "gemini-local"
              : "gemini-off"
          }`}
        />
        <span style={{ fontWeight: 600 }}>
          {status?.gemini?.enabled
            ? status.gemini.has_key
              ? `Gemini ${status.gemini.model.replace("gemini-", "").replace("-flash-lite", " Lite").replace("-flash", " Flash")}`
              : "Gemini Local"
            : "Gemini Off"}
        </span>
      </span>

      {market?.is_premarket && <span className="badge" title="Premarket session">Premarket</span>}
      {status?.risk?.risk_appetite != null && (
        <span className="badge" title={(status.risk.risk_appetite_reasons ?? []).join("; ") || "Dynamic risk appetite"}>
          Appetite {status.risk.risk_appetite.toFixed(2)}×
        </span>
      )}
      {status?.risk?.manual_kill_switch && (
        <span className="badge" style={{ color: "var(--red)" }} title={status.risk.manual_kill_reason || ""}>
          Kill switch ON
        </span>
      )}
      {status?.strategies_enabled && (
        <span className="badge" title={status.strategies_enabled.join(", ")}>
          {status.strategies_enabled.length} strategies
        </span>
      )}
      {status?.participation?.starvation_warnings?.length ? (
        <span className="badge" style={{ color: "var(--amber)" }}
          title={status.participation.starvation_warnings.join("\n")}>
          ⚠ {status.participation.starvation_warnings.length} starved
        </span>
      ) : null}
      {status?.shadow && (
        <span className="badge" title="Suppressed signals being shadow-scored">
          Shadow {status.shadow.open} open
        </span>
      )}
      {status?.overnight_shadow && (
        <span className="badge" title="Shadow overnight candidates (positions still flatten at EOD)">
          Overnight {status.overnight_shadow.open_candidates}
        </span>
      )}
      {status?.self_improve && (
        <span className="badge" title={`Self-improve ${status.self_improve.mode}; buffered ${status.self_improve.buffered_trades} trades`}>
          Self-improve {status.self_improve.enabled ? status.self_improve.mode : "off"}
        </span>
      )}
      {status?.last_error && (
        <span className="badge" style={{ color: "var(--red)" }} title={status.last_error}>
          ⚠ error
        </span>
      )}

      <div className="top-stats">
        <div className="stat">
          <span className="label">Equity</span>
          <span className="value num">{fmtMoney0(account?.equity)}</span>
        </div>
        {/* =============================================================================
        [MODIFIED 2026-10-23]: Add Realized / Unrealized breakdown tooltip to TopBar Day P&L
        ORIGINAL INTENT: TopBar showed Day P&L without explaining that it reflects total net equity
        change (including open position unrealized P&L).
        REASON FOR CHANGE: Prevent confusion when open positions cause Day P&L to differ from
        the sum of closed trades in the bottom tab.
        SAFE ROLLBACK: Original stat block preserved below.
        -----------------------------------------------------------------------------
        [PREVIOUS CODE - PRESERVED]:
        <div className="stat">
          <span className="label">Day P&L</span>
          <span className={`value num ${pnlClass(account?.day_pnl)}`}>
            {fmtSigned(account?.day_pnl)}{" "}
            <span style={{ fontSize: 11 }}>({fmtPct(account?.day_pnl_pct)})</span>
          </span>
        </div>
        -----------------------------------------------------------------------------
        [NEW CODE]: */}
        <div
          className="stat"
          title={
            stats?.day_realized_pnl != null && account?.day_pnl != null
              // [MODIFIED 2026-12-09]: Use marked position P&L instead of
              // the residual between broker equity and the local trade ledger.
              // ? `Day P&L (Net Equity Gain)\n• Realized: ${fmtSigned(stats.day_realized_pnl)}\n• Unrealized: ${fmtSigned(account.day_pnl - stats.day_realized_pnl)}`
              ? `Day P&L (Net Equity Change)\n• Ledger realized today: ${fmtSigned(stats.day_realized_pnl)}\n• Open position P&L: ${fmtSigned(openPositionPnl)}`
              : "Day P&L (Total Net Equity Gain)"
          }
        >
          <span className="label">Day P&L</span>
          <span className={`value num ${pnlClass(account?.day_pnl)}`}>
            {fmtSigned(account?.day_pnl)}{" "}
            <span style={{ fontSize: 11 }}>({fmtPct(account?.day_pnl_pct)})</span>
          </span>
        </div>
        {/* ============================================================================= */}
        <div className="stat">
          <span className="label">Drawdown</span>
          <span className="value num">{account ? `${account.drawdown_pct.toFixed(1)}%` : "—"}</span>
        </div>

        {/* =============================================================================
        // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
        // ORIGINAL INTENT: select lacked id/name attributes, causing console accessibility issues.
        // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
        // SAFE ROLLBACK: Previous element preserved below.
        // -----------------------------------------------------------------------------
        // [PREVIOUS CODE - PRESERVED]:
        // <select
        //   value={currentMode}
        //   disabled={running || busy}
        //   onChange={(e) => setMode(e.target.value)}
        //   title="Trading mode"
        // >
        // -----------------------------------------------------------------------------
        // [NEW CODE]: */}
        <select
          id="topbar-trading-mode-select"
          name="tradingMode"
          value={currentMode}
          disabled={running || busy}
          onChange={(e) => setMode(e.target.value)}
          title="Trading mode"
        >
        {/* ============================================================================= */}
          <option value="demo">Demo (offline)</option>
          <option value="paper">Paper</option>
          <option value="live" disabled={!status?.live_trading_enabled}>
            Live {status?.live_trading_enabled ? "" : "(disabled)"}
          </option>
        </select>
        <button
          type="button"
          className={`btn ${running ? "danger" : "success"}`}
          onClick={onStartStop}
          disabled={busy || status?.state === "halted"}
        >
          {busy ? "…" : running ? "■ Stop" : "▶ Start"}
        </button>
        <button type="button" className="btn" onClick={props.onBacktest}>Backtest</button>
        <button type="button" className="btn icon" onClick={props.onSettings} title="Settings" aria-label="Settings">⚙</button>
      </div>

      {liveConfirm && (
        <Modal narrow title="Confirm live trading" onClose={() => setLiveConfirm(false)}>
          <div className="modal-body">
            <p style={{ marginTop: 0 }}>
              You are about to start the engine in <b style={{ color: "var(--red)" }}>LIVE</b> mode.
              Orders will be placed with real money through your broker.
            </p>
            <p className="muted">Type <b className="mono">LIVE</b> to confirm.</p>
            {/* =============================================================================
            // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
            // ORIGINAL INTENT: Live confirmation input lacked id/name attributes.
            // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
            // SAFE ROLLBACK: Previous element preserved below.
            // -----------------------------------------------------------------------------
            // [PREVIOUS CODE - PRESERVED]:
            // <input
            //   type="text"
            //   className="mono"
            //   value={confirmText}
            //   onChange={(e) => setConfirmText(e.target.value)}
            //   placeholder="LIVE"
            //   style={{ width: "100%" }}
            //   autoFocus
            // />
            // -----------------------------------------------------------------------------
            // [NEW CODE]: */}
            <input
              id="topbar-live-confirm-input"
              name="confirmText"
              type="text"
              className="mono"
              value={confirmText}
              onChange={(e) => setConfirmText(e.target.value)}
              placeholder="LIVE"
              style={{ width: "100%" }}
              autoFocus
            />
            {/* ============================================================================= */}
          </div>
          <div className="modal-foot">
            <button type="button" className="btn ghost" onClick={() => setLiveConfirm(false)}>Cancel</button>
            <button
              type="button"
              className="btn danger"
              disabled={confirmText !== "LIVE" || busy}
              onClick={() => start("LIVE")}
            >
              Start live trading
            </button>
          </div>
        </Modal>
      )}
    </header>
  );
}
