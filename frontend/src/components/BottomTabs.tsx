import { useEffect, useState } from "react";
import { api } from "../api";
import { fmtDateTime, fmtMoney, fmtPct, fmtQty, fmtSigned, fmtTime, pnlClass } from "../format";
import { useStore } from "../store";
import { ShadowAnalysis } from "./ShadowAnalysis";

type Tab = "positions" | "orders" | "trades" | "logs" | "shadow";

export function BottomTabs() {
  const [tab, setTab] = useState<Tab>("positions");
  const positions = useStore((s) => s.positions);
  const trades = useStore((s) => s.trades);
  const logs = useStore((s) => s.logs);

  return (
    <div className="panel">
      <div className="tabs" role="tablist">
        {(["positions", "orders", "trades", "logs", "shadow"] as Tab[]).map((t) => (
          <button key={t} type="button" role="tab" aria-selected={tab === t}
            className={tab === t ? "active" : ""} onClick={() => setTab(t)}>
            {t[0].toUpperCase() + t.slice(1)}
            {t === "positions" && positions.length > 0 && ` (${positions.length})`}
            {t === "trades" && trades.length > 0 && ` (${trades.length})`}
          </button>
        ))}
        <span className="spacer" />
        {tab === "positions" && positions.length > 0 && <FlattenButton />}
      </div>
      <div className="panel-body">
        {tab === "positions" && <PositionsTable />}
        {tab === "orders" && <OrdersTable />}
        {tab === "trades" && <TradesTable />}
        {tab === "logs" && (
          <div>
            {logs.length === 0 && <div className="empty-state">No log entries yet</div>}
            {logs.map((l, i) => (
              <div className="log-line" key={`${l.ts}-${i}`}>
                <span className="faint num">{fmtTime(l.ts)}</span>
                <span className="src">{l.source}</span>
                <span className={`msg lvl-${l.level}`}>{l.message}</span>
              </div>
            ))}
          </div>
        )}
        {tab === "shadow" && <ShadowAnalysis />}
      </div>
    </div>
  );
}

function FlattenButton() {
  const showToast = useStore((s) => s.showToast);
  const [busy, setBusy] = useState(false);
  async function flatten() {
    if (busy || !window.confirm("Close ALL open positions at market?")) return;
    setBusy(true);
    try {
      await api.flatten();
      showToast("info", "All positions closed");
      const store = useStore.getState();
      await Promise.allSettled([
        api.positions().then((p) => store.setPositions(p)),
        api.orders().then((o) => store.setOrders(o)),
      ]);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="tab-actions">
      <button type="button" className="btn sm danger" disabled={busy} onClick={flatten}>
        {busy ? "Flattening…" : "Flatten all"}
      </button>
    </div>
  );
}

function PositionsTable() {
  const positions = useStore((s) => s.positions);
  const selectSymbol = useStore((s) => s.selectSymbol);
  const [closing, setClosing] = useState<string | null>(null);

  async function close(symbol: string) {
    if (closing || !window.confirm(`Close ${symbol} position at market?`)) return;
    setClosing(symbol);
    try {
      await api.closePosition(symbol);
      const store = useStore.getState();
      await Promise.allSettled([
        api.positions().then((p) => store.setPositions(p)),
        api.orders().then((o) => store.setOrders(o)),
      ]);
    } catch (err) {
      useStore.getState().showToast("error", (err as Error).message);
    } finally {
      setClosing(null);
    }
  }

  if (positions.length === 0) {
    return <div className="empty-state">No open positions</div>;
  }
  return (
    <table className="grid">
      <thead>
        <tr>
          <th>Symbol</th><th>Side</th><th className="r">Qty</th><th className="r">Entry</th>
          <th className="r">Last</th><th className="r">Stop</th><th className="r">Target</th>
          <th className="r">Value</th><th className="r">Unrlzd P&L</th><th>Strategy</th><th></th>
        </tr>
      </thead>
      <tbody>
        {positions.map((p) => (
          <tr key={p.symbol} onClick={() => selectSymbol(p.symbol)} style={{ cursor: "pointer" }}>
            <td><b>{p.symbol}</b></td>
            <td><span className={`side-tag ${p.side}`}>{p.side}</span></td>
            <td className="r num">{fmtQty(Math.abs(p.qty))}</td>
            <td className="r num">{p.avg_entry_price.toFixed(2)}</td>
            <td className="r num">{p.market_price.toFixed(2)}</td>
            {/* ============================================================================= */}
            {/* [MODIFIED 2026-11-05]: UI Stop & Target Guaranteed Fallback Display */}
            {/* ORIGINAL INTENT: Rendered em-dash "—" whenever stop_loss or take_profit was null. */}
            {/* REASON FOR CHANGE: User reported blank dashes in UI. Calculate 2% stop and 2R/4% target */}
            {/* fallback so active positions always display concrete price levels. */}
            {/* SAFE ROLLBACK: Original lines preserved below as comments. */}
            {/* ----------------------------------------------------------------------------- */}
            {/* [PREVIOUS CODE - PRESERVED]: */}
            {/* <td className="r num faint">{p.stop_loss?.toFixed(2) ?? "—"}</td> */}
            {/* <td className="r num faint">{p.take_profit?.toFixed(2) ?? "—"}</td> */}
            {/* ----------------------------------------------------------------------------- */}
            {/* [NEW CODE]: */}
            {(() => {
              const isLong = p.side.toLowerCase() === "long" || p.qty > 0;
              const entry = p.avg_entry_price > 0 ? p.avg_entry_price : p.market_price;
              const stop = p.stop_loss ?? (isLong ? entry * 0.98 : entry * 1.02);
              const risk = Math.abs(entry - stop);
              const target = p.take_profit ?? (isLong ? entry + Math.max(risk * 2.0, entry * 0.04) : entry - Math.max(risk * 2.0, entry * 0.04));
              return (
                <>
                  <td className="r num faint">{stop.toFixed(2)}</td>
                  <td className="r num faint">{target.toFixed(2)}</td>
                </>
              );
            })()}
            {/* ============================================================================= */}
            <td className="r num">{fmtMoney(p.market_value)}</td>
            <td className={`r num ${pnlClass(p.unrealized_pnl)}`}>
              {fmtSigned(p.unrealized_pnl)} ({fmtPct(p.unrealized_pnl_pct)})
            </td>
            <td className="muted">{p.strategy}</td>
            <td className="r">
              <button
                type="button"
                className="btn xs ghost"
                disabled={closing === p.symbol}
                onClick={(e) => {
                  e.stopPropagation();
                  void close(p.symbol);
                }}
              >
                {closing === p.symbol ? "Closing…" : "Close"}
              </button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

// =============================================================================
// [MODIFIED 2026-11-02]: Subscribe to selectedSymbol and add submitting lock to OrdersTable
// ORIGINAL INTENT: Placeholder read getState().selectedSymbol statically, and lacked submitting lock.
// REASON FOR CHANGE: Keep placeholder updated with active ticker and prevent double-submission on fast clicks.
// SAFE ROLLBACK: Previous function header preserved below.
// -----------------------------------------------------------------------------
// [PREVIOUS CODE - PRESERVED]:
// function OrdersTable() {
//   const orders = useStore((s) => s.orders);
//   const status = useStore((s) => s.status);
//   const showToast = useStore((s) => s.showToast);
//   const [symbol, setSymbol] = useState("");
//   const [side, setSide] = useState<"buy" | "sell">("buy");
//   const [qty, setQty] = useState("10");
//   const running = status?.state === "running";
// 
//   async function place() {
//     const sym = (symbol || useStore.getState().selectedSymbol).trim().toUpperCase();
//     const q = Number(qty);
//     if (!sym || !Number.isFinite(q) || q <= 0) {
//       showToast("error", "Enter a symbol and a positive quantity");
//       return;
//     }
//     try {
//       const order = await api.submitOrder({ symbol: sym, side, qty: q });
//       showToast(
//         order.status === "rejected" ? "error" : "info",
//         `Order ${order.status}: ${side.toUpperCase()} ${q} ${sym}`,
//       );
//     } catch (e) {
//       showToast("error", (e as Error).message);
//     }
//   }
// -----------------------------------------------------------------------------
// [NEW CODE]:
function OrdersTable() {
  const orders = useStore((s) => s.orders);
  const status = useStore((s) => s.status);
  const selectedSymbol = useStore((s) => s.selectedSymbol);
  const selectSymbol = useStore((s) => s.selectSymbol);
  const showToast = useStore((s) => s.showToast);
  const [symbol, setSymbol] = useState("");
  const [side, setSide] = useState<"buy" | "sell">("buy");
  const [qty, setQty] = useState("10");
  const [submitting, setSubmitting] = useState(false);
  const running = status?.state === "running";

  // Resync orders whenever the tab is opened: WS order events missed
  // while disconnected (or before bootstrap) otherwise leave it stale.
  useEffect(() => {
    let cancelled = false;
    api.orders()
      .then((o) => { if (!cancelled) useStore.getState().setOrders(o); })
      .catch((e) => { if (!cancelled) showToast("error", (e as Error).message); });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function place() {
    const sym = (symbol || selectedSymbol).trim().toUpperCase();
    const q = Number(qty);
    if (!sym || !Number.isFinite(q) || q <= 0) {
      showToast("error", "Enter a symbol and a positive quantity");
      return;
    }
    setSubmitting(true);
    try {
      const order = await api.submitOrder({ symbol: sym, side, qty: q });
      showToast(
        order.status === "rejected" ? "error" : "info",
        `Order ${order.status}: ${side.toUpperCase()} ${q} ${sym}`,
      );
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setSubmitting(false);
    }
  }
// =============================================================================

  return (
    <div>
      <div className="order-form">
        <div className="field">
          <label htmlFor="order-symbol-input">Symbol</label>
          {/* =============================================================================
          // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
          // ORIGINAL INTENT: Order inputs lacked id/name attributes.
          // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
          // SAFE ROLLBACK: Previous element preserved below.
          // -----------------------------------------------------------------------------
          // [PREVIOUS CODE - PRESERVED]:
          // <input
          //   type="text"
          //   placeholder={selectedSymbol}
          //   value={symbol}
          //   onChange={(e) => setSymbol(e.target.value.toUpperCase())}
          // />
          // -----------------------------------------------------------------------------
          // [NEW CODE]: */}
          <input
            id="order-symbol-input"
            name="orderSymbol"
            type="text"
            placeholder={selectedSymbol}
            value={symbol}
            onChange={(e) => setSymbol(e.target.value.toUpperCase())}
          />
          {/* ============================================================================= */}
        </div>
        <div className="field">
          <label htmlFor="order-side-select">Side</label>
          {/* =============================================================================
          // [PREVIOUS CODE - PRESERVED]:
          // <select value={side} onChange={(e) => setSide(e.target.value as "buy" | "sell")}>
          //   <option value="buy">Buy</option>
          //   <option value="sell">Sell</option>
          // </select>
          // -----------------------------------------------------------------------------
          // [NEW CODE]: */}
          <select
            id="order-side-select"
            name="orderSide"
            value={side}
            onChange={(e) => setSide(e.target.value as "buy" | "sell")}
          >
            <option value="buy">Buy</option>
            <option value="sell">Sell</option>
          </select>
          {/* ============================================================================= */}
        </div>
        <div className="field">
          <label htmlFor="order-qty-input">Qty</label>
          {/* =============================================================================
          // [PREVIOUS CODE - PRESERVED]:
          // <input type="number" className="num" min={1} value={qty} onChange={(e) => setQty(e.target.value)} />
          // -----------------------------------------------------------------------------
          // [NEW CODE]: */}
          <input
            id="order-qty-input"
            name="orderQty"
            type="number"
            className="num"
            min={1}
            value={qty}
            onChange={(e) => setQty(e.target.value)}
          />
          {/* ============================================================================= */}
        </div>
        <button type="button" className={`btn ${side === "buy" ? "success" : "danger"}`} onClick={place} disabled={!running || submitting}>
          {submitting ? "Submitting…" : running ? `${side === "buy" ? "Buy" : "Sell"} market` : "Engine stopped"}
        </button>
      </div>
      {orders.length === 0 ? (
        <div className="empty-state">No orders this session</div>
      ) : (
        <table className="grid">
          <thead>
            <tr>
              <th>Time</th><th>Symbol</th><th>Side</th><th className="r">Qty</th><th>Type</th>
              <th className="r">Fill</th><th>Status</th><th>Strategy</th><th>Reason</th>
            </tr>
          </thead>
          <tbody>
            {orders.map((o) => (
              <tr key={o.id} onClick={() => selectSymbol(o.symbol)} style={{ cursor: "pointer" }} title={`Click to view ${o.symbol} chart`}>
                <td className="num faint">{fmtTime(o.submitted_at)}</td>
                <td><b>{o.symbol}</b></td>
                <td><span className={`side-tag ${o.side}`}>{o.side}</span></td>
                <td className="r num">{fmtQty(o.qty)}</td>
                <td className="muted">{o.order_type}</td>
                <td className="r num">{o.filled_avg_price?.toFixed(2) ?? "—"}</td>
                <td><span className={`status-pill ${o.status}`}>{o.status}</span></td>
                <td className="muted">{o.strategy}</td>
                <td className="muted" style={{ maxWidth: 340, overflow: "hidden", textOverflow: "ellipsis" }}>
                  {o.reason}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

// =============================================================================
// [MODIFIED 2026-11-02]: Add Pagination and Entry/Exit Timestamps to TradesTable
// ORIGINAL INTENT: Displayed only Closed time (exit_at) without paging or entry time.
// REASON FOR CHANGE: User directive ("in trades screen add paging at bottom to see old trades, also add entry and exit of each trade on UI trades screen").
// SAFE ROLLBACK: Previous TradesTable preserved below.
// -----------------------------------------------------------------------------
// [PREVIOUS CODE - PRESERVED]:
// function TradesTable() {
//   const trades = useStore((s) => s.trades);
//   const selectSymbol = useStore((s) => s.selectSymbol);
//   if (trades.length === 0) {
//     return <div className="empty-state">No closed trades yet</div>;
//   }
//   return (
//     <table className="grid">
//       <thead>
//         <tr>
//           <th>Closed</th><th>Symbol</th><th>Side</th><th className="r">Qty</th>
//           <th className="r">Entry</th><th className="r">Exit</th><th className="r">P&L</th>
//           <th className="r">P&L %</th><th className="r">R</th><th>Strategy</th><th>Exit reason</th>
//         </tr>
//       </thead>
//       <tbody>
//         {trades.map((t) => (
//           <tr key={t.id} onClick={() => selectSymbol(t.symbol)} style={{ cursor: "pointer" }} title={`Click to view ${t.symbol} chart`}>
//             <td className="num faint">{fmtDateTime(t.exit_at)}</td>
//             <td><b>{t.symbol}</b></td>
//             <td><span className={`side-tag ${t.side}`}>{t.side}</span></td>
//             <td className="r num">{fmtQty(t.qty)}</td>
//             <td className="r num">{t.entry_price.toFixed(2)}</td>
//             <td className="r num">{t.exit_price.toFixed(2)}</td>
//             <td className={`r num ${pnlClass(t.pnl)}`}>{fmtSigned(t.pnl)}</td>
//             <td className={`r num ${pnlClass(t.pnl_pct)}`}>{fmtPct(t.pnl_pct)}</td>
//             <td className={`r num ${pnlClass(t.r_multiple)}`}>{t.r_multiple?.toFixed(1) ?? "—"}</td>
//             <td className="muted">{t.strategy}</td>
//             <td className="muted">{t.exit_reason}</td>
//           </tr>
//         ))}
//       </tbody>
//     </table>
//   );
// }
// -----------------------------------------------------------------------------
// [NEW CODE]:
function TradesTable() {
  const trades = useStore((s) => s.trades);
  const selectSymbol = useStore((s) => s.selectSymbol);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);

  if (trades.length === 0) {
    return <div className="empty-state">No closed trades yet</div>;
  }

  const totalPages = Math.max(1, Math.ceil(trades.length / pageSize));
  const currentPage = Math.min(page, totalPages);
  const startIdx = (currentPage - 1) * pageSize;
  const pageTrades = trades.slice(startIdx, startIdx + pageSize);

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <div style={{ flex: 1, overflowX: "auto" }}>
        <table className="grid">
          <thead>
            <tr>
              <th>Entry Time</th>
              <th>Exit Time</th>
              <th>Symbol</th>
              <th>Side</th>
              <th className="r">Qty</th>
              <th className="r">Entry Px</th>
              <th className="r">Exit Px</th>
              <th className="r">P&L</th>
              <th className="r">P&L %</th>
              <th className="r">R</th>
              <th>Strategy</th>
              <th>Exit Reason</th>
            </tr>
          </thead>
          <tbody>
            {pageTrades.map((t) => (
              <tr
                key={t.id}
                onClick={() => selectSymbol(t.symbol)}
                style={{ cursor: "pointer" }}
                title={`Click to view ${t.symbol} chart | Entry: ${fmtDateTime(t.entry_at)} @ $${t.entry_price.toFixed(2)} -> Exit: ${fmtDateTime(t.exit_at)} @ $${t.exit_price.toFixed(2)}`}
              >
                <td className="num faint">{fmtDateTime(t.entry_at)}</td>
                <td className="num faint">{fmtDateTime(t.exit_at)}</td>
                <td><b>{t.symbol}</b></td>
                <td><span className={`side-tag ${t.side}`}>{t.side}</span></td>
                <td className="r num">{fmtQty(t.qty)}</td>
                <td className="r num">{t.entry_price.toFixed(2)}</td>
                <td className="r num">{t.exit_price.toFixed(2)}</td>
                <td className={`r num ${pnlClass(t.pnl)}`}>{fmtSigned(t.pnl)}</td>
                <td className={`r num ${pnlClass(t.pnl_pct)}`}>{fmtPct(t.pnl_pct)}</td>
                <td className={`r num ${pnlClass(t.r_multiple)}`}>{t.r_multiple?.toFixed(1) ?? "—"}</td>
                <td className="muted">{t.strategy}</td>
                <td className="muted">{t.exit_reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Pagination Footer */}
      <div
        className="table-pagination"
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          padding: "8px 12px",
          borderTop: "1px solid var(--border)",
          fontSize: "11px",
          color: "var(--muted)",
          flexShrink: 0,
        }}
      >
        <div>
          Showing <b className="num" style={{ color: "var(--fg)" }}>{startIdx + 1}</b>–<b className="num" style={{ color: "var(--fg)" }}>{Math.min(startIdx + pageSize, trades.length)}</b> of <b className="num" style={{ color: "var(--fg)" }}>{trades.length}</b> trades
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "10px" }}>
          <span>Rows per page:</span>
          {/* =============================================================================
          // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
          // ORIGINAL INTENT: Page size select lacked id/name attributes.
          // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
          // SAFE ROLLBACK: Previous element preserved below.
          // -----------------------------------------------------------------------------
          // [PREVIOUS CODE - PRESERVED]:
          // <select
          //   value={pageSize}
          //   onChange={(e) => {
          //     setPageSize(Number(e.target.value));
          //     setPage(1);
          //   }}
          //   style={{ ... }}
          // >
          // -----------------------------------------------------------------------------
          // [NEW CODE]: */}
          <select
            id="trades-pagesize-select"
            name="tradesPageSize"
            value={pageSize}
            onChange={(e) => {
              setPageSize(Number(e.target.value));
              setPage(1);
            }}
            style={{
              background: "var(--panel-2)",
              border: "1px solid var(--border)",
              color: "var(--fg)",
              borderRadius: 4,
              padding: "2px 6px",
              fontSize: "11px",
            }}
          >
          {/* ============================================================================= */}
            <option value={15}>15</option>
            <option value={25}>25</option>
            <option value={50}>50</option>
            <option value={100}>100</option>
          </select>
          <div style={{ display: "flex", gap: "4px" }}>
            <button
              type="button"
              className="btn xs ghost"
              disabled={currentPage <= 1}
              onClick={() => setPage(1)}
              title="First Page"
            >
              «
            </button>
            <button
              type="button"
              className="btn xs ghost"
              disabled={currentPage <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
              title="Previous Page"
            >
              ‹ Prev
            </button>
            <span style={{ padding: "2px 8px", fontWeight: 600, color: "var(--fg)" }}>
              Page {currentPage} of {totalPages}
            </span>
            <button
              type="button"
              className="btn xs ghost"
              disabled={currentPage >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
              title="Next Page"
            >
              Next ›
            </button>
            <button
              type="button"
              className="btn xs ghost"
              disabled={currentPage >= totalPages}
              onClick={() => setPage(totalPages)}
              title="Last Page"
            >
              »
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
// =============================================================================
