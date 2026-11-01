import { useState } from "react";
import { api } from "../api";
import { fmtCompact, fmtPct, pnlClass } from "../format";
import { useStore } from "../store";

const REGIME_ICONS: Record<string, string> = {
  trend_up: "↗",
  trend_down: "↘",
  range: "↔",
  volatile: "⚡",
};

const MOVER_TAGS: Record<string, { label: string; cls: string; title: string }> = {
  gainer: { label: "▲ G", cls: "mover-gainer", title: "Scanner: top intraday gainer" },
  loser:  { label: "▼ L", cls: "mover-loser", title: "Scanner: top intraday loser" },
  gap:    { label: "⇪ GAP", cls: "mover-gap", title: "Scanner: gap mover" },
};

export function Watchlist() {
  const quotes = useStore((s) => s.quotes);
  const status = useStore((s) => s.status);
  const selected = useStore((s) => s.selectedSymbol);
  const selectSymbol = useStore((s) => s.selectSymbol);
  const showToast = useStore((s) => s.showToast);
  const [draft, setDraft] = useState("");

  const watchlist = status?.watchlist ?? [];
  const pinnedSymbols = new Set(status?.pinned_symbols ?? []);

  // Pinned symbols sort to top, followed by dynamic session movers
  const sortedWatchlist = [...watchlist].sort((a, b) => {
    const aPin = pinnedSymbols.has(a);
    const bPin = pinnedSymbols.has(b);
    if (aPin !== bPin) return aPin ? -1 : 1;
    return a.localeCompare(b);
  });

  const quoteBySymbol = new Map(quotes.map((q) => [q.symbol, q]));

  // =============================================================================
  // [MODIFIED 2026-11-02]: Support multiple comma-separated symbols in Watchlist input
  // ORIGINAL INTENT: Handled only single symbol string without splitting.
  // REASON FOR CHANGE: User directive ("on scanner i should be able to add , seperated symbols multiple").
  // SAFE ROLLBACK: Previous addSymbol function preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // async function addSymbol() {
  //   const sym = draft.trim().toUpperCase();
  //   if (!sym) return;
  //   try {
  //     await api.setWatchlist([...watchlist, sym]);
  //     setDraft("");
  //   } catch (e) {
  //     showToast("error", (e as Error).message);
  //   }
  // }
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  async function addSymbol() {
    const raw = draft.trim();
    if (!raw) return;
    const items = raw
      .split(/[,\s]+/)
      .map((s) => s.trim().toUpperCase())
      .filter((s) => s.length > 0);
    const newItems = items.filter((s) => !watchlist.includes(s));
    if (newItems.length === 0) {
      setDraft("");
      if (items.length > 0) {
        showToast("info", "All entered symbol(s) are already in watchlist");
      }
      return;
    }
    try {
      const merged = Array.from(new Set([...watchlist, ...newItems]));
      await api.setWatchlist(merged);
      setDraft("");
      showToast("info", `Added ${newItems.length} symbol${newItems.length > 1 ? "s" : ""}: ${newItems.join(", ")}`);
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }
  // =============================================================================

  async function removeSymbol(sym: string) {
    try {
      await api.setWatchlist(watchlist.filter((s) => s !== sym));
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  async function togglePin(e: React.MouseEvent, sym: string) {
    e.stopPropagation();
    const isPinned = pinnedSymbols.has(sym);
    try {
      await api.togglePin(sym, !isPinned);
      showToast("info", !isPinned ? `Pinned ${sym} (will not be purged)` : `Unpinned ${sym}`);
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  async function purgeDead(e: React.MouseEvent) {
    e.stopPropagation();
    try {
      const res = await api.purgeWatchlist();
      showToast("info", `Purged ${res.purged.length} unpinned tickers (${res.remaining.length} remaining)`);
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  return (
    <div className="panel">
      <div className="panel-head" style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <span>Watchlist</span>
        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
          <span className="faint">{watchlist.length}</span>
          <button
            className="btn xs purge-btn"
            title="Purge unpinned dead tickers from today's watchlist"
            onClick={purgeDead}
            style={{ fontSize: "10px", padding: "1px 5px" }}
          >
            Purge Dead
          </button>
        </div>
      </div>
      <div className="panel-body">
        {watchlist.length === 0 && <div className="empty-state">Add symbols below</div>}
        {sortedWatchlist.map((sym) => {
          const q = quoteBySymbol.get(sym);
          const isPinned = pinnedSymbols.has(sym);
          const tooltip = q
            ? `${sym} (${isPinned ? "Pinned" : "Dynamic Mover"}): $${q.price.toFixed(2)} | Day: ${fmtPct(q.change_pct)} | Gap: ${fmtPct(q.gap_pct ?? null)} | Vol: ${fmtCompact(q.volume)}`
            : `${sym} (${isPinned ? "Pinned" : "Dynamic Mover"})`;
          return (
            <div
              key={sym}
              className={`watch-row ${selected === sym ? "selected" : ""} ${isPinned ? "pinned-row" : ""}`}
              onClick={() => selectSymbol(sym)}
              title={tooltip}
            >
              <div className="watch-top">
                <span className="sym">
                  <button
                    className={`pin-btn ${isPinned ? "is-pinned" : ""}`}
                    title={isPinned ? `Pinned (permanent, never purged) — click to unpin` : `Click to pin ${sym} to permanent watchlist`}
                    onClick={(e) => togglePin(e, sym)}
                  >
                    {isPinned ? "📌" : "⚲"}
                  </button>
                  {sym}{" "}
                  {q?.regime && (
                    <span className="faint" title={q.regime}>
                      {REGIME_ICONS[q.regime] ?? ""}
                    </span>
                  )}
                  {q?.mover && MOVER_TAGS[q.mover] && (
                    <span className={`mover-tag ${MOVER_TAGS[q.mover].cls}`} title={MOVER_TAGS[q.mover].title}>
                      {MOVER_TAGS[q.mover].label}
                    </span>
                  )}
                </span>
                <span className="px num">{q ? q.price.toFixed(2) : "—"}</span>
              </div>
              <div className="watch-bot">
                <span className="sub">
                  Vol {q ? fmtCompact(q.volume) : "—"}
                  <button
                    className="del"
                    title={`Remove ${sym}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      removeSymbol(sym);
                    }}
                  >
                    ✕
                  </button>
                </span>
                <span className={`chg num ${pnlClass(q?.change_pct)}`}>
                  {fmtPct(q?.change_pct)}
                </span>
              </div>
            </div>
          );
        })}
      </div>
      <div className="watch-add">
        <input
          type="text"
          placeholder="Add symbol(s)… (e.g. AAPL, TSLA)"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && addSymbol()}
        />
        <button className="btn sm" onClick={addSymbol} title="Add symbol(s)">+</button>
      </div>
    </div>
  );
}
