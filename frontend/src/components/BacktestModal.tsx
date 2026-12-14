import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { fmtDateTime } from "../format";
import { useStore } from "../store";
import type { BacktestResult, BacktestSummary } from "../types";
import { EquityChart } from "./EquityChart";
import { Modal } from "./Modal";

const HISTORY_COLS = [
  { key: "time", label: "Time", defaultWidth: 110, align: "left" },
  { key: "symbols", label: "Symbols", defaultWidth: 230, align: "left" },
  { key: "days", label: "Days", defaultWidth: 55, align: "center" },
  { key: "return", label: "Return", defaultWidth: 80, align: "right" },
  { key: "max_dd", label: "Max DD", defaultWidth: 80, align: "right" },
  { key: "trades", label: "Trades", defaultWidth: 70, align: "right" },
  { key: "win_rate", label: "Win Rate", defaultWidth: 85, align: "right" },
  { key: "action", label: "", defaultWidth: 60, align: "center" },
] as const;

const METRIC_LABELS: [string, string, boolean][] = [
  // [key, label, colorize]
  ["total_return_pct", "Total return %", true],
  ["max_drawdown_pct", "Max drawdown %", false],
  ["sharpe", "Sharpe", false],
  ["sortino", "Sortino", false],
  ["win_rate", "Win rate %", false],
  ["profit_factor", "Profit factor", false],
  ["total_trades", "Trades", false],
  ["expectancy", "Expectancy $", true],
  ["avg_r", "Avg R", true],
  ["final_equity", "Final equity $", false],
];

export function BacktestModal(props: { onClose: () => void }) {
  const status = useStore((s) => s.status);
  const progress = useStore((s) => s.backtestProgress);
  const showToast = useStore((s) => s.showToast);

  const watchlist = status?.watchlist ?? [];
  const [symbols, setSymbols] = useState<string[]>(watchlist.slice(0, 3));
  const symbolsTouched = useRef(false);
  const [rangeMode, setRangeMode] = useState<"days" | "dates">("days");
  const [days, setDays] = useState("5");
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [mlGate, setMlGate] = useState(true);
  const [cash, setCash] = useState("100000");
  // Default scanner ON, matching the historical UI benchmark default
  // (scanner-off silently shrinks the universe to the picked symbols
  // and collapses trade count vs old runs). Toggle off for speed.
  const [disableScanner, setDisableScanner] = useState(false);
  const [running, setRunning] = useState(false);
  const [loadingRun, setLoadingRun] = useState(false);
  const [result, setResult] = useState<BacktestResult | null>(null);
  
  const [activeTab, setActiveTab] = useState<"new" | "history">("new");
  const [history, setHistory] = useState<BacktestSummary[]>([]);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [draftSymbol, setDraftSymbol] = useState("");

  // =============================================================================
  // [MODIFIED 2026-11-02]: Column resizing state for Backtest History table
  // ORIGINAL INTENT: History table used unconstrained columns that blew out table width.
  // REASON FOR CHANGE: User directive ("In backtest history update columns to resizable and make sure on resizing the trades auto allign and auto indent").
  // -----------------------------------------------------------------------------
  const [historyColWidths, setHistoryColWidths] = useState<number[]>(() =>
    HISTORY_COLS.map((c) => c.defaultWidth)
  );
  const [resizingCol, setResizingCol] = useState<{ index: number; startX: number; startWidth: number } | null>(null);

  const onMouseDownResize = (index: number, e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    setResizingCol({ index, startX: e.clientX, startWidth: historyColWidths[index] });
  };

  useEffect(() => {
    if (!resizingCol) return;
    const onMouseMove = (e: MouseEvent) => {
      const delta = e.clientX - resizingCol.startX;
      setHistoryColWidths((prev) => {
        const next = [...prev];
        next[resizingCol.index] = Math.max(35, resizingCol.startWidth + delta);
        return next;
      });
    };
    const onMouseUp = () => setResizingCol(null);
    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
    };
  }, [resizingCol]);
  // =============================================================================

  // =============================================================================
  // [MODIFIED 2026-11-02]: Refresh backtest history on tab switch and add manual helper
  // ORIGINAL INTENT: Only fetched history if history.length === 0, causing new runs to never appear.
  // REASON FOR CHANGE: Keep history list current after running a backtest.
  // SAFE ROLLBACK: Previous useEffect preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // useEffect(() => {
  //   if (activeTab === "history" && history.length === 0) {
  //     setLoadingHistory(true);
  //     api.backtests()
  //       .then(setHistory)
  //       .catch(e => showToast("error", (e as Error).message))
  //       .finally(() => setLoadingHistory(false));
  //   }
  // }, [activeTab]);
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  function fetchHistory() {
    setLoadingHistory(true);
    api.backtests()
      .then(setHistory)
      .catch((e) => showToast("error", (e as Error).message))
      .finally(() => setLoadingHistory(false));
  }

  useEffect(() => {
    if (activeTab === "history") {
      fetchHistory();
    }
  }, [activeTab]);
  // =============================================================================

  // Status may arrive after mount (WS bootstrap); seed symbols then,
  // unless the user already picked their own set.
  useEffect(() => {
    if (!symbolsTouched.current && symbols.length === 0 && watchlist.length > 0) {
      setSymbols(watchlist.slice(0, 3));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [watchlist.join(",")]);

  async function loadRun(id: string) {
    // Separate flag from `running`: loading a saved run is not a replay,
    // and conflating them disabled/enabled the wrong controls.
    setLoadingRun(true);
    setResult(null);
    try {
      const res = await api.backtest(id);
      setResult(res);
      setActiveTab("new");
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setLoadingRun(false);
    }
  }

  function toggleSymbol(sym: string) {
    symbolsTouched.current = true;
    setSymbols((prev) => (prev.includes(sym) ? prev.filter((s) => s !== sym) : [...prev, sym]));
  }

  // =============================================================================
  // [MODIFIED 2026-11-02]: Commit pending draftSymbol on run
  // ORIGINAL INTENT: Only symbols toggled or confirmed via Enter were sent.
  // REASON FOR CHANGE: Typing a symbol and immediately clicking "Run" ignored the typed input.
  // SAFE ROLLBACK: Previous run function start preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // async function run() {
  //   if (symbols.length === 0) {
  //     showToast("error", "Select at least one symbol");
  //     return;
  //   }
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  async function run() {
    let effectiveSymbols = [...symbols];
    if (draftSymbol.trim()) {
      const extra = draftSymbol
        .split(",")
        .map((s) => s.trim().toUpperCase())
        .filter((s) => s && !effectiveSymbols.includes(s));
      if (extra.length > 0) {
        effectiveSymbols = [...effectiveSymbols, ...extra];
        setSymbols(effectiveSymbols);
        setDraftSymbol("");
      }
    }
    if (effectiveSymbols.length === 0) {
      showToast("error", "Select at least one symbol");
      return;
    }
    // Blank is invalid, not 0 (Number("") === 0).
    const cashNum = Number(cash.trim());
    if (cash.trim() === "" || !Number.isFinite(cashNum) || cashNum <= 0) {
      showToast("error", "Starting cash must be a positive number");
      return;
    }
    const payload: {
      symbols: string[]; starting_cash: number; use_ml_gate: boolean;
      disable_scanner: boolean; days?: number;
      start_date?: string; end_date?: string;
    } = {
      symbols: effectiveSymbols,
      starting_cash: cashNum,
      use_ml_gate: mlGate,
      disable_scanner: disableScanner,
    };
    if (rangeMode === "days") {
      const daysNum = Number(days.trim());
      if (days.trim() === "" || !Number.isInteger(daysNum) || daysNum < 1 || daysNum > 90) {
        showToast("error", "Lookback days must be an integer 1-90");
        return;
      }
      payload.days = daysNum;
    } else {
      if (!startDate || !endDate) {
        showToast("error", "Please select both start and end dates");
        return;
      }
      const start = new Date(`${startDate}T00:00:00`);
      const end = new Date(`${endDate}T00:00:00`);
      if (isNaN(start.getTime()) || isNaN(end.getTime()) || start > end) {
        showToast("error", "Start date must be on or before end date");
        return;
      }
      payload.start_date = startDate;
      payload.end_date = endDate;
    }
    setRunning(true);
    setResult(null);
    try {
      const res = await api.runBacktest(payload);
      setResult(res);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setRunning(false);
    }
  }

  return (
    <Modal title="Backtest" onClose={props.onClose}>
      <div className="modal-body">
        <div style={{ display: "flex", gap: 16, marginBottom: 16, borderBottom: "1px solid var(--border)" }}>
          <button
            type="button"
            style={{ padding: "8px 0", background: "none", border: "none", color: activeTab === "new" ? "var(--fg)" : "var(--muted)", fontWeight: activeTab === "new" ? "bold" : "normal", cursor: "pointer", borderBottom: activeTab === "new" ? "2px solid var(--primary)" : "2px solid transparent" }}
            onClick={() => setActiveTab("new")}
          >
            New Run
          </button>
          <button
            type="button"
            style={{ padding: "8px 0", background: "none", border: "none", color: activeTab === "history" ? "var(--fg)" : "var(--muted)", fontWeight: activeTab === "history" ? "bold" : "normal", cursor: "pointer", borderBottom: activeTab === "history" ? "2px solid var(--primary)" : "2px solid transparent" }}
            onClick={() => setActiveTab("history")}
          >
            History
          </button>
        </div>

        {activeTab === "new" ? (
          <>
            <div className="form-grid">
          <div className="field" style={{ gridColumn: "1 / -1" }}>
            {/* =============================================================================
            [MODIFIED 2026-11-02]: Add Select all and Clear all buttons to backtest symbols
            ORIGINAL INTENT: Only individual symbol toggle buttons were available.
            REASON FOR CHANGE: User directive ("in backtest screen add 2 buttons clear all and select all").
            ----------------------------------------------------------------------------- */}
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
              <label style={{ margin: 0 }}>Symbols ({symbols.length} selected)</label>
              <div style={{ display: "flex", gap: "8px" }}>
                <button
                  type="button"
                  className="btn xs ghost"
                  onClick={() => {
                    symbolsTouched.current = true;
                    const all = Array.from(new Set([...watchlist, ...symbols]));
                    setSymbols(all);
                  }}
                  title="Select all available symbols"
                >
                  Select all
                </button>
                <button
                  type="button"
                  className="btn xs ghost"
                  onClick={() => { symbolsTouched.current = true; setSymbols([]); }}
                  title="Clear all selected symbols"
                >
                  Clear all
                </button>
              </div>
            </div>
            {/* ============================================================================= */}
            <div className="row" style={{ flexWrap: "wrap", gap: "8px", alignItems: "center" }}>
              {Array.from(new Set([...watchlist, ...symbols])).map((sym) => (
                <button
                  type="button"
                  aria-pressed={symbols.includes(sym)}
                  key={sym}
                  className={`btn sm ${symbols.includes(sym) ? "primary" : "ghost"}`}
                  onClick={() => toggleSymbol(sym)}
                >
                  {sym}
                </button>
              ))}
              {/* =============================================================================
              // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
              // ORIGINAL INTENT: Backtest symbol input lacked id/name attributes.
              // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
              // SAFE ROLLBACK: Previous element preserved below.
              // -----------------------------------------------------------------------------
              // [PREVIOUS CODE - PRESERVED]:
              // <input
              //   type="text"
              //   placeholder="Add symbol…"
              //   value={draftSymbol}
              //   ...
              // />
              // -----------------------------------------------------------------------------
              // [NEW CODE]: */}
              <input
                id="backtest-draft-symbol-input"
                name="draftSymbol"
                type="text"
                placeholder="Add symbol…"
                value={draftSymbol}
                onChange={(e) => setDraftSymbol(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    const newSyms = draftSymbol
                      .split(",")
                      .map((s) => s.trim().toUpperCase())
                      .filter((s) => s && !symbols.includes(s));
                    if (newSyms.length > 0) {
                      setSymbols([...symbols, ...newSyms]);
                    }
                    setDraftSymbol("");
                  }
                }}
                style={{ width: 300, padding: "4px 8px", border: "1px solid var(--border)", borderRadius: 4, background: "var(--bg)", color: "var(--fg)" }}
              />
              {/* ============================================================================= */}
            </div>
          </div>
          <div className="field">
            <label htmlFor="backtest-range-mode-select">Mode</label>
            {/* =============================================================================
            // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
            // ORIGINAL INTENT: Backtest inputs lacked id/name attributes.
            // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
            // SAFE ROLLBACK: Previous element preserved below.
            // -----------------------------------------------------------------------------
            // [PREVIOUS CODE - PRESERVED]:
            // <select className="num" value={rangeMode} onChange={(e) => setRangeMode(e.target.value as any)}>
            //   <option value="days">Lookback (days)</option>
            //   <option value="dates">Date Range</option>
            // </select>
            // -----------------------------------------------------------------------------
            // [NEW CODE]: */}
            <select
              id="backtest-range-mode-select"
              name="rangeMode"
              className="num"
              value={rangeMode}
              onChange={(e) => setRangeMode(e.target.value as any)}
            >
              <option value="days">Lookback (days)</option>
              <option value="dates">Date Range</option>
            </select>
            {/* ============================================================================= */}
          </div>
          {rangeMode === "days" ? (
            <div className="field">
              <label htmlFor="backtest-days-input">Lookback (days)</label>
              <input
                id="backtest-days-input"
                name="lookbackDays"
                type="number" className="num" min={1} max={90} value={days}
                onChange={(e) => setDays(e.target.value)}
              />
              <span className="hint">Demo/synthetic: any range. Yahoo 1m data: ≤7 days.</span>
            </div>
          ) : (
            <div className="field row" style={{ gap: 8 }}>
              <div style={{ flex: 1 }}>
                <label htmlFor="backtest-start-date-input">Start Date</label>
                <input
                  id="backtest-start-date-input"
                  name="startDate"
                  type="date"
                  className="num"
                  style={{ width: "100%" }}
                  value={startDate}
                  onChange={(e) => setStartDate(e.target.value)}
                />
              </div>
              <div style={{ flex: 1 }}>
                <label htmlFor="backtest-end-date-input">End Date</label>
                <input
                  id="backtest-end-date-input"
                  name="endDate"
                  type="date"
                  className="num"
                  style={{ width: "100%" }}
                  value={endDate}
                  onChange={(e) => setEndDate(e.target.value)}
                />
              </div>
            </div>
          )}
          <div className="field">
            <label htmlFor="backtest-cash-input">Starting cash</label>
            <input
              id="backtest-cash-input"
              name="startingCash"
              type="number" className="num" min={1000} step={1000} value={cash}
              onChange={(e) => setCash(e.target.value)}
            />
          </div>
          <div className="field">
            <label>AI signal gate</label>
            <div className="row">
              <button type="button" aria-pressed={mlGate} aria-label="Toggle AI signal gate" className={`switch ${mlGate ? "on" : ""}`} onClick={() => setMlGate(!mlGate)} />
              <span className="muted">{mlGate ? "ML/heuristic gate on" : "raw strategy signals"}</span>
            </div>
          </div>
          <div className="field">
            <label>Disable scanner</label>
            <div className="row">
              <button type="button" aria-pressed={disableScanner} aria-label="Toggle disable scanner" className={`switch ${disableScanner ? "on" : ""}`} onClick={() => setDisableScanner(!disableScanner)} />
              <span className="muted">{disableScanner ? "Scanner off" : "Dynamic scanning on"}</span>
            </div>
          </div>
        </div>

        {(running || progress != null) && (
          <div>
            <div className="progress-bar">
              <div className="fill" style={{ width: `${Math.round((progress ?? 0) * 100)}%` }} />
            </div>
            <div className="muted" style={{ fontSize: 11 }}>
              Replaying bars through the live engine stack…
            </div>
          </div>
        )}

        {result && (
          <div style={{ marginTop: 14 }}>
            <div className="metric-grid">
              {METRIC_LABELS.map(([key, label, colorize]) => {
                const metrics = result.metrics || {};
                const v = metrics[key];
                const cls = colorize && typeof v === "number" ? (v >= 0 ? "pos" : "neg") : "";
                return (
                  <div className="metric-card" key={key}>
                    <div className="k">{label}</div>
                    <div className={`v num ${cls}`}>{v ?? "—"}</div>
                  </div>
                );
              })}
            </div>
            <div style={{ border: "1px solid var(--border)", borderRadius: 8, padding: "6px 4px" }}>
              <EquityChart curve={result.equity_curve || []} height={180} />
            </div>
            {Array.isArray(result.warnings) && result.warnings.length > 0 && (
              <div className="muted" style={{ marginTop: 8, fontSize: 11 }}>
                {result.warnings.map((w, i) => (
                  <div key={i}>⚠ {w}</div>
                ))}
              </div>
            )}
            <div style={{ maxHeight: 220, overflowY: "auto", marginTop: 12, border: "1px solid var(--border)", borderRadius: 8 }}>
              <table className="grid">
                <thead>
                  <tr>
                    <th>Entry Time</th><th>Exit Time</th><th>Symbol</th><th>Side</th><th className="r">Qty</th>
                    <th className="r">Entry</th><th className="r">Exit</th><th className="r">P&L</th>
                    <th className="r">R</th><th>Strategy</th><th>Exit</th>
                  </tr>
                </thead>
                <tbody>
                  {(result.trades || []).map((t, idx) => (
                    <tr key={t.id || `${t.symbol}-${t.entry_at}-${idx}`}>
                      <td className="num faint" style={{ whiteSpace: "nowrap" }}>{fmtDateTime(t.entry_at)}</td>
                      <td className="num faint" style={{ whiteSpace: "nowrap" }}>{fmtDateTime(t.exit_at)}</td>
                      <td><b>{t.symbol}</b></td>
                      <td><span className={`side-tag ${t.side}`}>{t.side}</span></td>
                      <td className="r num">{t.qty}</td>
                      <td className="r num">{typeof t.entry_price === "number" ? t.entry_price.toFixed(2) : (t.entry_price ?? "—")}</td>
                      <td className="r num">{typeof t.exit_price === "number" ? t.exit_price.toFixed(2) : (t.exit_price ?? "—")}</td>
                      <td className={`r num ${typeof t.pnl === "number" && t.pnl >= 0 ? "pos" : "neg"}`}>{typeof t.pnl === "number" ? t.pnl.toFixed(2) : (t.pnl ?? "—")}</td>
                      <td className="r num">{typeof t.r_multiple === "number" ? t.r_multiple.toFixed(1) : (t.r_multiple ?? "—")}</td>
                      <td className="muted">{t.strategy}</td>
                      <td className="muted">{t.exit_reason}</td>
                    </tr>
                  ))}
                  {(!result.trades || result.trades.length === 0) && (
                    <tr><td colSpan={11} className="muted">No trades in this run</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        )}
          </>
        ) : (
          <div className="history-list">
            {loadingHistory && <div className="muted">Loading history...</div>}
            {!loadingHistory && history.length === 0 && <div className="muted">No backtest history found.</div>}
            {/* =============================================================================
            [MODIFIED 2026-11-02]: Resizable History table with auto-aligned and auto-indented trades
            ORIGINAL INTENT: Static table layout blew out horizontal width when symbols list was long.
            REASON FOR CHANGE: Enable user column resizing, prevent blowout with ellipsis, and cleanly indent trades and metrics.
            ----------------------------------------------------------------------------- */}
            {!loadingHistory && history.length > 0 && (
              <table className="grid resizable" style={{ tableLayout: "fixed", width: "100%" }}>
                <thead>
                  <tr>
                    {HISTORY_COLS.map((col, idx) => (
                      <th
                        key={col.key}
                        className={col.align === "right" ? "r" : ""}
                        style={{
                          width: historyColWidths[idx],
                          position: "relative",
                          userSelect: "none",
                          textAlign: col.align as any,
                          paddingRight: col.align === "right" ? "12px" : "8px",
                          boxSizing: "border-box",
                        }}
                      >
                        <span>{col.label}</span>
                        {idx < HISTORY_COLS.length - 1 && (
                          <div
                            className={`th-resizer ${resizingCol?.index === idx ? "is-resizing" : ""}`}
                            onMouseDown={(e) => onMouseDownResize(idx, e)}
                            title="Drag to resize column"
                          />
                        )}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {history.map((h) => {
                    const symbolsList = Array.isArray(h.symbols)
                      ? h.symbols
                      : typeof h.symbols === "string"
                      ? (h.symbols as string).split(",").map((s) => s.trim()).filter(Boolean)
                      : [];
                    const symbolsStr = symbolsList.join(", ");
                    const retPct = typeof h.total_return_pct === "number" && !isNaN(h.total_return_pct)
                      ? `${h.total_return_pct >= 0 ? "+" : ""}${h.total_return_pct.toFixed(2)}%`
                      : "—";
                    const maxDd = typeof h.max_drawdown_pct === "number" && !isNaN(h.max_drawdown_pct)
                      ? `${h.max_drawdown_pct.toFixed(2)}%`
                      : "—";
                    const winRate = typeof h.win_rate === "number" && !isNaN(h.win_rate)
                      ? `${h.win_rate.toFixed(1)}%`
                      : "—";
                    const totalTrades = typeof h.total_trades === "number" ? h.total_trades : "—";

                    return (
                      <tr key={h.id}>
                        <td className="muted" style={{ width: historyColWidths[0], overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {fmtDateTime(h.created_at)}
                        </td>
                        <td
                          style={{ width: historyColWidths[1], overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
                          title={h.name ? `${h.name} — ${symbolsStr}` : symbolsStr}
                        >
                          {h.name && <div style={{ fontWeight: 600, whiteSpace: "normal" }}>{h.name}</div>}
                          {symbolsStr || "—"}
                        </td>
                        <td style={{ width: historyColWidths[2], textAlign: "center" }}>
                          {h.days ?? "—"}
                        </td>
                        <td
                          className={`r num ${typeof h.total_return_pct === "number" ? (h.total_return_pct >= 0 ? "pos" : "neg") : ""}`}
                          style={{ width: historyColWidths[3], textAlign: "right", paddingRight: "12px" }}
                        >
                          {retPct}
                        </td>
                        <td className="r num" style={{ width: historyColWidths[4], textAlign: "right", paddingRight: "12px" }}>
                          {maxDd}
                        </td>
                        <td className="r num" style={{ width: historyColWidths[5], textAlign: "right", paddingRight: "12px" }}>
                          {totalTrades}
                        </td>
                        <td className="r num" style={{ width: historyColWidths[6], textAlign: "right", paddingRight: "12px" }}>
                          {winRate}
                        </td>
                        <td className="r" style={{ width: historyColWidths[7], textAlign: "center" }}>
                          <button type="button" className="btn sm ghost" disabled={loadingRun || running} onClick={() => loadRun(h.id)}>{loadingRun ? "Loading…" : "View"}</button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        )}
      </div>
      <div className="modal-foot">
        <button type="button" className="btn ghost" onClick={props.onClose}>Close</button>
        {activeTab === "new" && (
          <button type="button" className="btn primary" onClick={run}
            disabled={running || loadingRun || progress != null}>
            {running || progress != null ? "Running…" : "Run backtest"}
          </button>
        )}
      </div>
    </Modal>
  );
}
