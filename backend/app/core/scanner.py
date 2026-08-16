"""Dynamic Watchlist Scanner — purpose-built for 01 Original.

Two-stage pipeline:

  Stage 0  Live mover injection (Alpaca screener, fail-open)
  Stage 1  Pre-filter + tagging  (~41 static + live movers → ~25)
  Stage 2  Composite score + selection   (~25 → top 12)

Mover sources (priority order):
  1. Alpaca screener API (/v1beta1/screener/stocks/movers) — real-time top 20
     gainers and top 20 losers by change_percent. Requires Alpaca keys.
  2. Bar-computed fallback — derived from daily bars already in cache.
     Used when screener is unavailable (demo mode, missing keys, API error).

All movers are injected into Stage 1 alongside the 41-symbol static pool.
The existing SignalPipeline ML gate remains the final authority on entries.
No SPY crash guard — risk manager already handles drawdown limits.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from enum import Enum

try:
    from app.core.applog import applog      # Bot_QA / Alpha-Bot Master layout
except ImportError:
    from app.core.logging import applog     # 01 Original layout

import pandas as pd
import numpy as np
from zoneinfo import ZoneInfo
from app.data.manager import DataManager


class ScannerOutcome(Enum):
    SUCCESS_NONEMPTY = "SUCCESS_NONEMPTY"
    SUCCESS_EMPTY    = "SUCCESS_EMPTY"
    FAILED           = "FAILED"


# ---------------------------------------------------------------------------
# Curated base pool — high-liquidity candidates across 6 sectors.
# Kept at ~41 so every scan completes in a few seconds.
# The mover discovery below adds any stock that's actually moving today.
# ---------------------------------------------------------------------------
SYMBOL_POOL: dict[str, list[str]] = {
    "mega_cap": [
        "AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA", "GOOGL", "AVGO",
    ],
    "semis": [
        "AMD", "MU", "QCOM", "INTC", "AMAT", "LRCX", "SMCI", "MRVL",
    ],
    "cloud_ai": [
        "CRM", "NOW", "SNOW", "PLTR", "CRWD", "PANW", "NET", "DDOG",
    ],
    "financials": [
        "GS", "MS", "JPM", "COIN", "HOOD", "PYPL",
    ],
    "high_beta": [
        "MARA", "RIVN", "SOFI", "HIMS", "NBIS", "UBER", "SHOP",
    ],
    "etfs": [
        "SPY", "QQQ", "XLK", "TQQQ",
    ],
}

CANDIDATE_POOL: list[str] = sorted({
    sym for syms in SYMBOL_POOL.values() for sym in syms
})

_SECTOR: dict[str, str] = {
    sym: sector
    for sector, syms in SYMBOL_POOL.items()
    for sym in syms
}

# Tuning
_TARGET_SYMBOLS     = 12    # final watchlist size
_MAX_PER_SECTOR     = 3     # diversity cap per sector
_MIN_BARS           = 5     # minimum daily bars required
_MAX_LAG_DAYS       = 4     # staleness (handles long weekends)
_FETCH_SEM          = 8     # concurrent fetch limit
_MIN_PRICE          = 5.0   # minimum stock price
_GAP_THRESHOLD_PCT  = 0.5   # gap >= 0.5% -> flagged as gap mover
_MOVER_THRESHOLD_PCT = 0.5  # intraday move >= 0.5% -> flagged as gainer/loser
_MOVER_SCORE_BOOST  = 0.25  # composite score boost for flagged movers


class MarketScanner:
    """Two-stage dynamic scanner.

    Stage 0 — Alpaca screener (or bar fallback) → inject live movers
    Stage 1 — filter all symbols on price, liquidity, freshness; tag movers
    Stage 2 — composite score + sector diversity → top 12 symbols
    """

    def __init__(
        self,
        data_manager: DataManager,
        core_watchlist: list[str],
        risk_config=None,
    ) -> None:
        self.data           = data_manager
        self.core_watchlist = core_watchlist
        self.risk_config    = risk_config
        self._last_symbols: list[str] = []
        # Cache screener result for 15 min to avoid hammering the API
        self._screener_cache: list[dict] | None = None
        self._screener_cache_time: datetime | None = None
        self._SCREENER_TTL = timedelta(minutes=15)

    # ------------------------------------------------------------------
    # Stage 0 — Live mover injection via Alpaca screener
    # ------------------------------------------------------------------

    async def _fetch_alpaca_movers(self, as_of: datetime) -> list[dict]:
        """Query Alpaca's screener endpoint for real-time top gainers/losers.

        Returns a list of dicts: {symbol, direction, change_pct, price}
        Returns [] on any failure so the scanner continues with bar fallback.
        """
        now = datetime.now(UTC)
        
        # Disable live screener if scanning for a historical date
        if as_of.date() < now.date():
            return []

        # Return cached result if still fresh
        if (
            self._screener_cache is not None
            and self._screener_cache_time is not None
            and (now - self._screener_cache_time) < self._SCREENER_TTL
        ):
            return self._screener_cache

        provider = self.data.provider
        client   = getattr(provider, "_client", None)
        if client is None:
            return []   # not Alpaca provider (demo/yahoo mode)

        def _call_screener() -> list[dict]:
            """Synchronous call to Alpaca's movers endpoint via SDK get()."""
            resp = client.get("/v1beta1/screener/stocks/movers", {"by": "change_percent", "top": 20})
            movers: list[dict] = []
            raw_gainers = resp.get("gainers", []) if isinstance(resp, dict) else []
            raw_losers  = resp.get("losers",  []) if isinstance(resp, dict) else []
            for entry in raw_gainers:
                sym    = str(entry.get("symbol", "")).upper()
                price  = float(entry.get("price", 0.0) or 0.0)
                change = float(entry.get("percent_change", 0.0) or entry.get("change_percent", 0.0) or 0.0)
                if sym and price >= _MIN_PRICE:
                    movers.append({"symbol": sym, "direction": "gainer", "change_pct": change, "price": price})
            for entry in raw_losers:
                sym    = str(entry.get("symbol", "")).upper()
                price  = float(entry.get("price", 0.0) or 0.0)
                change = float(entry.get("percent_change", 0.0) or entry.get("change_percent", 0.0) or 0.0)
                if sym and price >= _MIN_PRICE:
                    movers.append({"symbol": sym, "direction": "loser",  "change_pct": change, "price": price})
            return movers

        try:
            movers = await asyncio.to_thread(_call_screener)
            gainers = [m for m in movers if m["direction"] == "gainer"]
            losers  = [m for m in movers if m["direction"] == "loser"]
            applog.info(
                "scanner",
                f"[Alpaca] Screener: {len(gainers)} gainers, {len(losers)} losers "
                f"| top gainers: {[m['symbol'] for m in gainers[:5]]} "
                f"| top losers: {[m['symbol'] for m in losers[:5]]}"
            )
            self._screener_cache      = movers
            self._screener_cache_time = now
            return movers
        except Exception as exc:
            applog.debug("scanner", f"[Alpaca] Screener unavailable ({exc}) — using bar fallback")
            return []


    # ------------------------------------------------------------------
    # Stage 1 — fetch + filter + tag movers
    # ------------------------------------------------------------------

    async def _stage1(self, as_of: datetime) -> list[dict]:
        from app.config import get_settings
        cfg       = self.risk_config or get_settings().risk_config()
        min_price = max(cfg.min_price, _MIN_PRICE)
        min_dv    = cfg.min_avg_dollar_volume * 390

        # --- Stage 0: Alpaca screener → extra symbols to evaluate ---
        alpaca_movers   = await self._fetch_alpaca_movers(as_of)
        alpaca_by_sym   = {m["symbol"]: m for m in alpaca_movers}
        alpaca_symbols  = list(alpaca_by_sym.keys())

        # Combine static pool + Alpaca live symbols (deduplicated)
        all_symbols = sorted(set(CANDIDATE_POOL) | set(alpaca_symbols))
        applog.info("scanner", f"[Stage1] Evaluating {len(all_symbols)} symbols ({len(CANDIDATE_POOL)} static + {len(set(alpaca_symbols) - set(CANDIDATE_POOL))} live)")

        start = as_of - timedelta(days=25)
        sem   = asyncio.Semaphore(_FETCH_SEM)

        async def _check(symbol: str) -> dict | None:
            async with sem:
                try:
                    df = await self.data.history(symbol, "1Day", start, as_of, prefer_cache=True)
                    if df is None or len(df) < _MIN_BARS:
                        return None

                    # Staleness check
                    latest = df.index[-1]
                    now_et = as_of.astimezone(ZoneInfo("America/New_York"))
                    lag    = now_et - pd.Timestamp(latest).tz_convert(ZoneInfo("America/New_York"))
                    if lag > timedelta(days=_MAX_LAG_DAYS):
                        return None

                    price = float(df["close"].iloc[-1])
                    if price < min_price:
                        return None

                    avg_vol = float(df["volume"].mean())
                    if avg_vol * price < min_dv:
                        return None

                    # Scoring metrics
                    last_vol   = float(df["volume"].iloc[-1])
                    rvol       = last_vol / avg_vol if avg_vol > 0 else 0.0
                    atr_pct    = float(((df["high"] - df["low"]) / df["close"] * 100.0).mean())
                    prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else price
                    today_open = float(df["open"].iloc[-1])
                    mom3       = float((price / df["close"].iloc[-4] - 1.0) * 100.0) if len(df) >= 4 else 0.0

                    # Gap: today's open vs yesterday's close
                    gap_pct      = (today_open - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0
                    intraday_pct = (price - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0

                    # Alpaca screener overrides bar-computed direction tags when available
                    alpaca_info  = alpaca_by_sym.get(symbol)
                    if alpaca_info:
                        # Use Alpaca's real-time change_pct for more accurate tagging
                        intraday_pct = alpaca_info["change_pct"]
                        # Sector: mark live movers not in our static pool
                        sector = _SECTOR.get(symbol, "live_mover")
                    else:
                        sector = _SECTOR.get(symbol, "other")

                    is_gap_mover = abs(gap_pct)    >= _GAP_THRESHOLD_PCT
                    is_gainer    = intraday_pct     >= _MOVER_THRESHOLD_PCT
                    is_loser     = intraday_pct     <= -_MOVER_THRESHOLD_PCT

                    return {
                        "symbol":       symbol,
                        "sector":       sector,
                        "price":        price,
                        "rvol":         rvol,
                        "atr_pct":      atr_pct,
                        "gap_pct":      abs(gap_pct),
                        "gap_dir":      gap_pct,
                        "mom3":         abs(mom3),
                        "mom3_signed":  mom3,
                        "intraday_pct": intraday_pct,
                        "is_gap_mover": is_gap_mover,
                        "is_gainer":    is_gainer,
                        "is_loser":     is_loser,
                    }
                except Exception as exc:
                    applog.debug("scanner", f"[Stage1] {symbol} skipped: {exc}")
                    return None

        results  = await asyncio.gather(*[_check(s) for s in all_symbols])
        passed   = [r for r in results if r is not None]

        gainers  = [c for c in passed if c["is_gainer"]]
        losers   = [c for c in passed if c["is_loser"]]
        gaps     = [c for c in passed if c["is_gap_mover"]]

        applog.info(
            "scanner",
            f"[Stage1] {len(passed)}/{len(CANDIDATE_POOL)} passed | "
            f"gap_movers={len(gaps)} gainers={len(gainers)} losers={len(losers)}"
        )

        if gainers:
            top_g = sorted(gainers, key=lambda c: c["intraday_pct"], reverse=True)[:3]
            g_summary = [(c["symbol"], f"+{c['intraday_pct']:.1f}%") for c in top_g]
            applog.info("scanner", f"[Stage1] Top gainers: {g_summary}")

        if losers:
            top_l = sorted(losers, key=lambda c: c["intraday_pct"])[:3]
            l_summary = [(c["symbol"], f"{c['intraday_pct']:.1f}%") for c in top_l]
            applog.info("scanner", f"[Stage1] Top losers:  {l_summary}")

        return passed

    # ------------------------------------------------------------------
    # Stage 2 — composite score + mover boost + sector diversity
    # ------------------------------------------------------------------

    @staticmethod
    def _stage2(candidates: list[dict]) -> list[str]:
        if not candidates:
            return []

        def _rank(vals: list[float]) -> list[float]:
            arr   = np.array(vals, dtype=float)
            order = arr.argsort()
            ranks = np.empty_like(order, dtype=float)
            ranks[order] = np.arange(len(arr)) / max(len(arr) - 1, 1)
            return ranks.tolist()

        rvol_r = _rank([c["rvol"]    for c in candidates])
        gap_r  = _rank([c["gap_pct"] for c in candidates])
        atr_r  = _rank([c["atr_pct"] for c in candidates])
        mom_r  = _rank([c["mom3"]    for c in candidates])

        for i, c in enumerate(candidates):
            score = 0.35 * rvol_r[i] + 0.30 * mom_r[i] + 0.20 * gap_r[i] + 0.15 * atr_r[i]

            # Boost symbols that are actually moving today — they deserve priority
            if c["is_gap_mover"]:
                score += _MOVER_SCORE_BOOST
            if c["is_gainer"] or c["is_loser"]:
                score += _MOVER_SCORE_BOOST

            c["score"] = score

        ranked = sorted(candidates, key=lambda c: c["score"], reverse=True)

        selected: list[str]           = []
        sector_counts: dict[str, int] = {}

        for c in ranked:
            sector = c.get("sector", "other")
            if sector_counts.get(sector, 0) >= _MAX_PER_SECTOR:
                continue
            selected.append(c["symbol"])
            sector_counts[sector] = sector_counts.get(sector, 0) + 1
            if len(selected) >= _TARGET_SYMBOLS:
                break

        applog.info("scanner", f"[Stage2] Selected {len(selected)}: {selected}")
        return selected

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def run(self, as_of: datetime | None = None) -> tuple[ScannerOutcome, list[str]]:
        """Execute the two-stage scan. Returns (outcome, watchlist)."""
        try:
            now    = as_of or datetime.now(UTC)
            stage1 = await self._stage1(now)

            if not stage1:
                applog.warning("scanner", "[Scanner] No candidates passed Stage 1 — keeping existing watchlist")
                return ScannerOutcome.SUCCESS_EMPTY, []

            final = self._stage2(stage1)
            if not final:
                return ScannerOutcome.SUCCESS_EMPTY, []

            # Always keep core watchlist symbols that the strategies rely on,
            # filling any remaining slots up to _TARGET_SYMBOLS + 2
            for anchor in self.core_watchlist:
                if anchor not in final and len(final) < _TARGET_SYMBOLS + 2:
                    final.append(anchor)

            self._last_symbols = final
            return ScannerOutcome.SUCCESS_NONEMPTY, final

        except Exception as exc:
            applog.error("scanner", f"[Scanner] Pipeline failed: {exc}")
            return ScannerOutcome.FAILED, []


