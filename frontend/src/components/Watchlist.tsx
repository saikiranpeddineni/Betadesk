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

// =============================================================================
// [ADDED 2026-11-02]: TopPinIcon component representing top-down view of pushpin/thumbtack
// ORIGINAL INTENT: Watchlist previously used plain text emojis "📌" and "⚲" in ticker header
// REASON FOR CHANGE: User directive: "for pinned it should show top view of pin", matching uploaded visual
// SAFE ROLLBACK: Component can be safely removed or bypassed
// -----------------------------------------------------------------------------
function TopPinIcon({ size = 12 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      style={{ verticalAlign: "middle", display: "inline-block" }}
    >
      <defs>
        <radialGradient id="pinBaseGlow" cx="40%" cy="40%" r="60%">
          <stop offset="0%" stopColor="#4ade80" />
          <stop offset="70%" stopColor="#22c55e" />
          <stop offset="100%" stopColor="#15803d" />
        </radialGradient>
        <radialGradient id="pinCapGrad" cx="35%" cy="35%" r="65%">
          <stop offset="0%" stopColor="#bbf7d0" />
          <stop offset="35%" stopColor="#4ade80" />
          <stop offset="85%" stopColor="#16a34a" />
          <stop offset="100%" stopColor="#14532d" />
        </radialGradient>
        <filter id="pinGlow" x="-20%" y="-20%" width="140%" height="140%">
          <feDropShadow dx="0" dy="0" stdDeviation="1.5" floodColor="#22c55e" floodOpacity="0.7" />
        </filter>
      </defs>
      {/* Outer flange ring */}
      <circle cx="12" cy="12" r="10.5" fill="url(#pinBaseGlow)" filter="url(#pinGlow)" />
      <circle cx="12" cy="12" r="10" stroke="#86efac" strokeWidth="0.8" opacity="0.6" fill="none" />
      {/* Mid bevel groove */}
      <circle cx="12" cy="12" r="8" fill="#14532d" opacity="0.5" />
      {/* Elevated center head / cap */}
      <circle cx="12" cy="12" r="6.8" fill="url(#pinCapGrad)" />
      {/* Gloss reflection highlight */}
      <ellipse cx="10" cy="9" rx="2.5" ry="1.5" fill="#ffffff" opacity="0.45" />
    </svg>
  );
}
// =============================================================================

export function Watchlist() {
  const quotes = useStore((s) => s.quotes);
  const status = useStore((s) => s.status);
  const selected = useStore((s) => s.selectedSymbol);
  const selectSymbol = useStore((s) => s.selectSymbol);
  const showToast = useStore((s) => s.showToast);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState<string | null>(null);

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
    if (busy) return;
    setBusy("add");
    try {
      const merged = Array.from(new Set([...watchlist, ...newItems]));
      await api.setWatchlist(merged);
      setDraft("");
      showToast("info", `Added ${newItems.length} symbol${newItems.length > 1 ? "s" : ""}: ${newItems.join(", ")}`);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setBusy(null);
    }
  }
  // =============================================================================

  async function removeSymbol(sym: string) {
    if (busy || !window.confirm(`Remove ${sym} from the watchlist?`)) return;
    setBusy(sym);
    try {
      await api.setWatchlist(watchlist.filter((s) => s !== sym));
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function togglePin(e: React.MouseEvent, sym: string) {
    e.stopPropagation();
    if (busy) return;
    const isPinned = pinnedSymbols.has(sym);
    setBusy(sym);
    try {
      await api.togglePin(sym, !isPinned);
      showToast("info", !isPinned ? `Pinned ${sym} (will not be purged)` : `Unpinned ${sym}`);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function purgeDead(e: React.MouseEvent) {
    e.stopPropagation();
    if (busy || !window.confirm("Purge all unpinned tickers from today's watchlist?")) return;
    setBusy("purge");
    try {
      const res = await api.purgeWatchlist();
      showToast("info", `Purged ${res.purged.length} unpinned tickers (${res.remaining.length} remaining)`);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="panel">
      <div className="panel-head" style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <span>Watchlist</span>
        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
          <span className="faint">{watchlist.length}</span>
          <button
            type="button"
            disabled={busy === "purge"}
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
                  {/* =============================================================================
                  // [MODIFIED 2026-11-02]: Pin button relocated from watch-top sym to watch-bot before Vol
                  // ORIGINAL INTENT: Render pin button next to ticker in top row
                  // REASON FOR CHANGE: User request: "also move the pin below to ticker before vol"
                  // SAFE ROLLBACK: Previous button preserved below
                  // -----------------------------------------------------------------------------
                  // <button
                  //   className={`pin-btn ${isPinned ? "is-pinned" : ""}`}
                  //   title={isPinned ? `Pinned (permanent, never purged) — click to unpin` : `Click to pin ${sym} to permanent watchlist`}
                  //   onClick={(e) => togglePin(e, sym)}
                  // >
                  //   {isPinned ? "📌" : "⚲"}
                  // </button>
                  // ============================================================================= */}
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
                  {/* =============================================================================
                  // [MODIFIED 2026-11-02]: Render pin button before Vol; pinned shows TopPinIcon, unpinned shows 📌
                  // ORIGINAL INTENT: Vol label was directly first child in watch-bot .sub
                  // REASON FOR CHANGE: User request: "in watch list pin symbol whatever is shown now should be shown to unpinned and for pinned it should show top view of pin also move the pin below to ticker before vol"
                  // SAFE ROLLBACK: Previous layout preserved in comments
                  // -----------------------------------------------------------------------------
                  // Vol {q ? fmtCompact(q.volume) : "—"}
                  // ----------------------------------------------------------------------------- */}
                  <button
                    type="button"
                    aria-pressed={isPinned}
                    aria-label={`${isPinned ? "Unpin" : "Pin"} ${sym}`}
                    disabled={busy === sym}
                    className={`pin-btn ${isPinned ? "is-pinned" : ""}`}
                    title={isPinned ? `Pinned (permanent, never purged) — click to unpin` : `Click to pin ${sym} to permanent watchlist`}
                    onClick={(e) => togglePin(e, sym)}
                  >
                    {isPinned ? <TopPinIcon /> : "📌"}
                  </button>
                  Vol {q ? fmtCompact(q.volume) : "—"}
                  <button
                    type="button"
                    aria-label={`Remove ${sym}`}
                    disabled={busy === sym}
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
        {/* =============================================================================
        // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
        // ORIGINAL INTENT: Watchlist symbol input lacked id/name attributes.
        // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
        // SAFE ROLLBACK: Previous element preserved below.
        // -----------------------------------------------------------------------------
        // [PREVIOUS CODE - PRESERVED]:
        // <input
        //   type="text"
        //   placeholder="Add symbol(s)… (e.g. AAPL, TSLA)"
        //   value={draft}
        //   onChange={(e) => setDraft(e.target.value)}
        //   onKeyDown={(e) => e.key === "Enter" && addSymbol()}
        // />
        // -----------------------------------------------------------------------------
        // [NEW CODE]: */}
        <input
          id="watchlist-add-symbol-input"
          name="addSymbolDraft"
          type="text"
          placeholder="Add symbol(s)… (e.g. AAPL, TSLA)"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && addSymbol()}
        />
        {/* ============================================================================= */}
        <button type="button" className="btn sm" disabled={busy === "add"} onClick={addSymbol} title="Add symbol(s)" aria-label="Add symbol(s)">+</button>
      </div>
    </div>
  );
}
