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
  const sortedWatchlist = [...watchlist].sort((a, b) => a.localeCompare(b));
  const quoteBySymbol = new Map(quotes.map((q) => [q.symbol, q]));

  async function addSymbol() {
    const sym = draft.trim().toUpperCase();
    if (!sym) return;
    try {
      await api.setWatchlist([...watchlist, sym]);
      setDraft("");
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  async function removeSymbol(sym: string) {
    try {
      await api.setWatchlist(watchlist.filter((s) => s !== sym));
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  return (
    <div className="panel">
      <div className="panel-head">
        <span>Watchlist</span>
        <span className="faint">{watchlist.length}</span>
      </div>
      <div className="panel-body">
        {watchlist.length === 0 && <div className="empty-state">Add symbols below</div>}
        {sortedWatchlist.map((sym) => {
          const q = quoteBySymbol.get(sym);
          const tooltip = q
            ? `${sym}: $${q.price.toFixed(2)} | Day: ${fmtPct(q.change_pct)} | Gap: ${fmtPct(q.gap_pct ?? null)} | Vol: ${fmtCompact(q.volume)}`
            : sym;
          return (
            <div
              key={sym}
              className={`watch-row ${selected === sym ? "selected" : ""}`}
              onClick={() => selectSymbol(sym)}
              title={tooltip}
            >
              <div className="watch-top">
                <span className="sym">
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
          placeholder="Add symbol…"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && addSymbol()}
          maxLength={8}
        />
        <button className="btn sm" onClick={addSymbol}>+</button>
      </div>
    </div>
  );
}
