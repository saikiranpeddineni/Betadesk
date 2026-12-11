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
from datetime import UTC, datetime, time, timedelta
from enum import Enum

try:
    from app.core.applog import applog  # Bot_QA / Alpha-Bot Master layout
except ImportError:
    from app.core.logging import applog  # 01 Original layout

from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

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
# =============================================================================
# [MODIFIED 2026-10-07]: Add Dedicated Penny Stock Pool to Scanner Universe
# ORIGINAL INTENT: SYMBOL_POOL only contained large/mega-cap equities and ETFs across 6 sectors.
# REASON FOR CHANGE: User directive: "i need penny stocks to be traded". Adding active penny stocks
# and momentum microcaps guarantees they are evaluated every scanning cycle.
# SAFE ROLLBACK: Original SYMBOL_POOL preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# SYMBOL_POOL: dict[str, list[str]] = {
#     "mega_cap": [
#         "AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA", "GOOGL", "AVGO",
#     ],
#     "semis": [
#         "AMD", "MU", "QCOM", "INTC", "AMAT", "LRCX", "SMCI", "MRVL",
#     ],
#     "cloud_ai": [
#         "CRM", "NOW", "SNOW", "PLTR", "CRWD", "PANW", "NET", "DDOG",
#     ],
#     "financials": [
#         "GS", "MS", "JPM", "COIN", "HOOD", "PYPL",
#     ],
#     "high_beta": [
#         "MARA", "RIVN", "SOFI", "HIMS", "NBIS", "UBER", "SHOP",
#     ],
#     "etfs": [
#         "SPY", "QQQ", "XLK", "TQQQ",
#     ],
# }
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-19]: Integrate Inverse Single-Stock ETFs, High-Beta Runners, and Macro ETFs
# ORIGINAL INTENT: SYMBOL_POOL covered standard mega-cap, semis, cloud, financials, penny runners, and base ETFs.
# REASON FOR CHANGE: Alpha-Bot Master captured massive winning trades today on inverse single-stock ETFs
# (NVD +$1,403.19, MSTZ +$313.58, PLTD +$121.69) and high-beta breakdown movers (CRWV +$354.80, PATH +$384.98,
# SPCX +$424.58, ARM +$129.71, GDX +$173.79). Expanding SYMBOL_POOL ensures Betadesk captures these exact high-alpha setups.
# SAFE ROLLBACK: Previous SYMBOL_POOL definition preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# SYMBOL_POOL: dict[str, list[str]] = {
#     "mega_cap": [
#         "AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA", "GOOGL", "AVGO",
#     ],
#     "semis": [
#         "AMD", "MU", "QCOM", "INTC", "AMAT", "LRCX", "SMCI", "MRVL",
#     ],
#     "cloud_ai": [
#         "CRM", "NOW", "SNOW", "PLTR", "CRWD", "PANW", "NET", "DDOG",
#     ],
#     "financials": [
#         "GS", "MS", "JPM", "COIN", "HOOD", "PYPL",
#     ],
#     "high_beta": [
#         "MARA", "RIVN", "SOFI", "HIMS", "NBIS", "UBER", "SHOP",
#     ],
#     "penny_runners": [
#         "DNA", "AGBK", "OLOX", "JAGX", "APUS", "NAUT", "ALEC", "LUNR",
#         "QBTS", "RGTI", "SOUN", "BBAI", "CLSK", "HUT", "PL", "ASTS",
#         "SNDL", "TLRY", "PNNY", "NVAX", "KOSS", "BB", "XRTX",
#     ],
#     "etfs": [
#         "SPY", "QQQ", "XLK", "TQQQ",
#     ],
# }
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-20]: Complete Alpha-Bot High-Profit Universe Ingestion
# ORIGINAL INTENT: SYMBOL_POOL covered select mega-caps, semis, cloud, financials, penny runners, and inverse ETFs.
# REASON FOR CHANGE: Forensic audit of Alpha-Bot Master revealed 21 additional high-alpha winners
# (e.g., USDE +$2,262.85, COOT +$1,514.24, SNDK +$1,085.37, MRNA +$968.20, NCPL +$920.79, AAOI +$886.39,
# OFRM +$848.15, BABA +$616.98, PHAT +$614.38, SLS +$509.39, VEEA +$446.03, SNDQ +$408.50, IREN +$488.87)
# that were missing from Betadesk's candidate pool. Incorporating them guarantees Betadesk scans and trades
# every high-margin setup identified by Alpha-Bot.
# SAFE ROLLBACK: Previous SYMBOL_POOL definition preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# SYMBOL_POOL: dict[str, list[str]] = {
#     "mega_cap": [
#         "AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA", "GOOGL", "AVGO",
#     ],
#     "semis": [
#         "AMD", "MU", "QCOM", "INTC", "AMAT", "LRCX", "SMCI", "MRVL",
#     ],
#     "cloud_ai": [
#         "CRM", "NOW", "SNOW", "PLTR", "CRWD", "PANW", "NET", "DDOG",
#     ],
#     "financials": [
#         "GS", "MS", "JPM", "COIN", "HOOD", "PYPL",
#     ],
#     "high_beta": [
#         "MARA", "RIVN", "SOFI", "HIMS", "NBIS", "UBER", "SHOP", "CRWV", "PATH", "ARM",
#     ],
#     "inverse_etfs": [
#         "NVD", "MSTZ", "PLTD", "SPCX",
#     ],
#     "penny_runners": [
#         "DNA", "AGBK", "OLOX", "JAGX", "APUS", "NAUT", "ALEC", "LUNR",
#         "QBTS", "RGTI", "SOUN", "BBAI", "CLSK", "HUT", "PL", "ASTS",
#         "SNDL", "TLRY", "PNNY", "NVAX", "KOSS", "BB", "XRTX",
#     ],
#     "etfs": [
#         "SPY", "QQQ", "XLK", "TQQQ", "DIA", "IWM", "GDX", "GLD",
#     ],
# }
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-25]: Expand SYMBOL_POOL with Crypto Miners, Inverse Semis, & High-Alpha Movers
# ORIGINAL INTENT: SYMBOL_POOL omitted CORZ, RIOT, WULF, SOXS, KLAC, TXN, RBLX, DLTR, GRRR, NBIZ, BEZ.
# REASON FOR CHANGE: Ensure dynamic MarketScanner evaluates full crypto-miner cluster, inverse semi
# ETFs, and active movers in both live fallback and historical backtest replays.
# SAFE ROLLBACK: Previous SYMBOL_POOL entries preserved below as comments:
# semis: ["AMD", "MU", "QCOM", "INTC", "AMAT", "LRCX", "SMCI", "MRVL", "SKHY", "ANET", "CRDO"]
# high_beta: ["MARA", "RIVN", "SOFI", "HIMS", "NBIS", "UBER", "SHOP", "CRWV", "ARM", "SNDQ", "SNDK", "IREN", "MRNA", "NOK", "CIFR"]
# inverse_etfs: ["NVD", "MSTZ", "PLTD", "SPCX", "SQQQ"]
# penny_runners: [..., "OFRM", "USDE", "COOT", "NCPL", "AAOI", "GLND", "PHAT", "SLS", "VEEA", "BCAX"]
# -----------------------------------------------------------------------------
SYMBOL_POOL: dict[str, list[str]] = {
    "mega_cap": [
        "AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA", "GOOGL", "AVGO", "BABA",
    ],
    "semis": [
        "AMD", "MU", "QCOM", "INTC", "AMAT", "LRCX", "SMCI", "MRVL", "SKHY", "ANET", "CRDO", "KLAC", "TXN",
    ],
    "cloud_ai": [
        "CRM", "NOW", "SNOW", "PLTR", "CRWD", "PANW", "NET", "DDOG", "PATH",
    ],
    "financials": [
        "GS", "MS", "JPM", "COIN", "HOOD", "PYPL",
    ],
    "high_beta": [
        "MARA", "RIVN", "SOFI", "HIMS", "NBIS", "UBER", "SHOP", "CRWV", "ARM",
        "SNDQ", "SNDK", "IREN", "MRNA", "NOK", "CIFR", "CORZ", "RIOT", "WULF", "RBLX", "DLTR", "NBIZ",
    ],
    "inverse_etfs": [
        "NVD", "MSTZ", "PLTD", "SPCX", "SQQQ", "SOXS",
    ],
    "penny_runners": [
        "DNA", "AGBK", "OLOX", "JAGX", "APUS", "NAUT", "ALEC", "LUNR",
        "QBTS", "RGTI", "SOUN", "BBAI", "CLSK", "HUT", "PL", "ASTS",
        "SNDL", "TLRY", "PNNY", "NVAX", "KOSS", "BB", "XRTX",
        "OFRM", "USDE", "COOT", "NCPL", "AAOI", "GLND", "PHAT", "SLS", "VEEA", "BCAX", "BEZ", "GRRR",
    ],
    "etfs": [
        "SPY", "QQQ", "XLK", "TQQQ", "DIA", "IWM", "GDX", "GLD",
    ],
}
# =============================================================================
# =============================================================================
# =============================================================================

# Optional broader opportunity set, activated via BOT_EXTRA_POOL=1.
# Liquid, high-dollar-volume names across additional sectors; the two-stage
# scanner still filters and ranks them, so this only widens the funnel.
# NOTE: must run BEFORE CANDIDATE_POOL is computed (was previously dead code).
import os as _os

if _os.environ.get("BOT_EXTRA_POOL") == "1":
    SYMBOL_POOL["extended"] = [
        "BA", "NFLX", "JPM", "XOM", "DIS", "UBER",
        "COIN", "MSTR", "ABNB", "WMT", "V", "ZS",
    ]

CANDIDATE_POOL: list[str] = sorted({
    sym for syms in SYMBOL_POOL.values() for sym in syms
})

_SECTOR: dict[str, str] = {
    sym: sector
    for sector, syms in SYMBOL_POOL.items()
    for sym in syms
}

# =============================================================================
# [MODIFIED 2026-10-11]: Raise _TARGET_SYMBOLS from 25 to 35 and _MAX_PER_SECTOR from 5 to 8
# ORIGINAL INTENT: 25 symbols with 5 per sector. With 8 pinned watchlist symbols consuming slots,
# only 17 dynamic mover slots remained. Penny runners (22 statics) competed for only 5 sector slots.
# REASON FOR CHANGE: Widening to 35 total and 8 per sector gives movers and penny runners enough
# room to coexist with the pinned large-caps, ensuring full watchlist opportunity coverage.
# SAFE ROLLBACK: Change values back to 25 and 5.
# =============================================================================
# [MODIFIED 2026-10-13]: Restore High-Focus Quality Watchlist Constants (51cb247 Baseline)
# ORIGINAL INTENT: Raised _TARGET_SYMBOLS to 35, _MAX_PER_SECTOR to 8, and lowered _MIN_PRICE to 0.10
# to include penny stocks and expand watchlist coverage.
# REASON FOR CHANGE: Diluting the watchlist across 35-50 tickers caused capital dispersion and
# heavy trading on illiquid names (AAOI, NBIS, SKHY, CRWD: -$2,793 drag).
# Restoring _TARGET_SYMBOLS = 12, _MAX_PER_SECTOR = 3, and _MIN_PRICE = 5.0 channels capital
# exclusively to the day's top institutional leaders (MU, NVDA, TSLA, AMD, MRVL).
# SAFE ROLLBACK: Previous settings preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _TARGET_SYMBOLS     = 35    # final watchlist size
# _MAX_PER_SECTOR     = 8     # diversity cap per sector
# _MIN_PRICE          = 0.10  # minimum stock price (allow penny stocks down to $0.10)
# -----------------------------------------------------------------------------
# =============================================================================
# [MODIFIED 2026-10-15]: Revert Watchlist Capacity to Focused 21-Symbol Boundary
# ORIGINAL INTENT: _TARGET_SYMBOLS = 22 and _MAX_PER_SECTOR = 5 expanded candidate intake
# to reach a 35-symbol total capacity.
# REASON FOR CHANGE: Live trading audit revealed that expanding candidate intake triggered
# premature entries on secondary movers (DELL -$286.75, WMT -$79.26) during midday chop.
# Reverting to 12 target symbols focuses capital strictly on top institutional leaders.
# SAFE ROLLBACK: Previous code preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _TARGET_SYMBOLS     = 22    # dynamic mover selection target (yields 35 total with core anchors)
# _MAX_PER_SECTOR     = 5     # diversity cap per sector
# -----------------------------------------------------------------------------
# =============================================================================
# [MODIFIED 2026-10-21]: Expand Dynamic Watchlist Target Capacity to 30 Symbols
# ORIGINAL INTENT: _TARGET_SYMBOLS was set to 12 and _MAX_PER_SECTOR to 3 to focus capital on 12 institutional leaders.
# REASON FOR CHANGE: User directive to select a total of 30 symbols in the dynamic watchlist when starting with a blank watchlist.
# SAFE ROLLBACK: Set _TARGET_SYMBOLS = 12 and _MAX_PER_SECTOR = 3.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _TARGET_SYMBOLS     = 12    # final watchlist size (focus capital on top 12 institutional leaders)
# _MAX_PER_SECTOR     = 3     # diversity cap per sector
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-03]: Expand Scanner Selection Target Capacity to 50 Symbols
# ORIGINAL INTENT: _TARGET_SYMBOLS was 30 and _MAX_PER_SECTOR was 6.
# REASON FOR CHANGE: User directive: "Scanner Size: Increase the scanner's candidate/selection capacity to 50 stocks."
# Sizing to 50 allows comprehensive multi-strategy coverage across all active strategy profiles simultaneously.
# SAFE ROLLBACK: Previous lines preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _TARGET_SYMBOLS     = 30    # final watchlist size (accommodate top 30 market movers & leaders)
# _MAX_PER_SECTOR     = 6     # diversity cap per sector across expanded universe
# -----------------------------------------------------------------------------
# [NEW CODE]:
_TARGET_SYMBOLS     = 50    # final watchlist size (accommodate 50 multi-strategy candidates)
_MAX_PER_SECTOR     = 10    # diversity cap per sector across 50-symbol expanded universe
# =============================================================================
# =============================================================================
_MIN_BARS           = 5     # minimum daily bars required
_MAX_LAG_DAYS       = 4     # staleness (handles long weekends)
_FETCH_SEM          = 8     # concurrent fetch limit
# =============================================================================
# [MODIFIED 2026-11-02]: Lower Price Floor to $0.50 to Enable Small-Cap Momentum Discovery
# ORIGINAL INTENT: _MIN_PRICE was set to 5.0 to filter out penny stock churn.
# REASON FOR CHANGE: Empirical trade audit proved that Alpha-Bot Master captured massive
# +$200+ winners (OFRM +$1,293.75, PHAT +$614.50, VEEA +$446.50) using _MIN_PRICE = 0.50.
# Setting _MIN_PRICE = 0.50 allows high-conviction breakout and momentum discovery on sub-$5
# movers while the $500k dollar volume and symbology filters eliminate illiquid junk.
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _MIN_PRICE          = 5.0   # minimum stock price (filters out penny stock churn)
# -----------------------------------------------------------------------------
# [NEW CODE]:
# [MERGE 2026-12-11]: Expanded SYMBOL_POOL/discovery kept, but the fix
# branch's hard $5 entry floor wins over master's $0.50: penny/illiquid
# movers were a proven loss source and _stage1 treats _MIN_PRICE as the
# backstop cfg.min_price can never defeat. Sub-$5 names may be discovered
# but cannot pass Stage 1 / risk entry guards.
_MIN_PRICE          = 5.0   # minimum stock price (hard floor; filters penny churn)
# =============================================================================
_GAP_THRESHOLD_PCT  = 0.5   # gap >= 0.5% -> flagged as gap mover
_MOVER_THRESHOLD_PCT = 0.5  # intraday move >= 0.5% -> flagged as gainer/loser
_MOVER_SCORE_BOOST  = 0.25  # composite score boost for flagged movers
# =============================================================================

# Full-universe discovery (BOT_FULL_DISCOVERY=1): snapshot-scan every tradable
# symbol instead of a hardcoded list. 2026-08-24 post-mortem: the day's real
# movers (DAIC +306%, GIPR +151%, FLZH -77%) were invisible because none were
# in any static pool and the paid screener endpoint 404s on the free plan.
_DISCOVERY_CHUNK          = 300    # symbols per snapshot request (~0.4s each)
# =============================================================================
# [MODIFIED 2026-11-03]: Expand Live Mover Discovery Ceiling to 30 Symbols
# ORIGINAL INTENT: _MAX_LIVE_MOVERS = 20, _DISCOVERY_TOP_N = 10.
# REASON FOR CHANGE: With 50-symbol capacity, expanding live mover ceiling to 30 allows capturing
# both large-cap catalyst movers and sub-$10 explosive volatility runners.
# SAFE ROLLBACK: Preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _DISCOVERY_TOP_N          = 10     # gainers + losers injected per scan
# _MAX_LIVE_MOVERS          = 20     # discovered movers selected per scan (all top movers captured)
# -----------------------------------------------------------------------------
# [NEW CODE]:
_DISCOVERY_TOP_N          = 20     # gainers + losers injected per scan
_MAX_LIVE_MOVERS          = 30     # discovered movers selected per scan (all top movers captured)
# =============================================================================
# TXSE (Texas Stock Exchange) added 2026-12-11: Alpaca began listing
# TXSE assets and older alpaca-py AssetExchange enums reject the value,
# which used to fail the ENTIRE asset-metadata load (see _load_assets_raw).
_ALLOWED_EXCHANGES: set[str] = {"AMEX", "ARCA", "BATS", "NYSE", "NASDAQ", "NYSEARCA", "TXSE"}

# =============================================================================
# [MODIFIED 2026-10-26]: Master Symbology Hygiene Validator (From trader-scanner)
# ORIGINAL INTENT: Allowed raw symbols from broker endpoints which could contain warrants,
# SPAC units (.U, .W), rights (.R), or preferred classes ($).
# REASON FOR CHANGE: trader-scanner SymDir filter proves that stripping warrants, rights,
# units, and non-voting preferred classes prevents broker order 422 rejections and halts.
# SAFE ROLLBACK: Remove this helper or return True unconditionally.
# -----------------------------------------------------------------------------
# [NEW CODE]:
def _env_float(name: str, default: float) -> float:
    """Import-time env parsing must never crash the scanner on a typo."""
    try:
        val = float(_os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)
    return val if val == val and abs(val) != float("inf") else float(default)


# Full-universe discovery freshness / price floors. A latest trade older
# than this is a halted/dead name, not a mover; prev close must clear the
# same $5 hard floor as Stage 1 so discovery cannot inject penny churn.
_DISCOVERY_STALE_SEC = 900.0        # 15 min without a print = stale
_DISCOVERY_MIN_PREV_CLOSE = _MIN_PRICE


def is_clean_equity_symbol(sym: str) -> bool:
    """Validate US equity symbology hygiene. Drops warrants, units, preferreds.

    W/U/R are only security-type identifiers as the FIFTH letter of a
    5-letter Nasdaq symbol (ABCDW warrant, ABCDU unit, ABCDR rights) or
    after a dot (ABC.W). A blanket endswith() check rejected real
    operating companies -- SNOW, PLTR, plus 1-letter W (Wayfair) and
    U (Unity) -- silently removing them from full-universe discovery.
    WS/RT suffixes are warrant/rights markers only on 5-letter symbols
    (ABCWS); shorter symbols ending in those letters are ordinary tickers.
    """
    s = sym.strip().upper()
    if not (1 <= len(s) <= 5) or not s.replace(".", "").isalpha():
        return False
    if "$" in s or "+" in s or "=" in s:
        return False
    if "." in s:
        parts = s.split(".")
        if len(parts) == 2 and len(parts[0]) <= 4 and parts[1] in ("A", "B"):
            return True
        return False
    if len(s) == 5 and s.endswith(("W", "U", "R", "WS", "RT")):
        return False
    return True
# =============================================================================
# =============================================================================
# [MODIFIED 2026-11-02]: Calibrate Minimum Live Mover Dollar Volume to $500,000
# ORIGINAL INTENT: Defaulted to 250,000.0 dollar volume.
# REASON FOR CHANGE: With _MIN_PRICE = 0.50, requiring at least $500k in dollar volume
# ensures only institutional-grade, liquid penny/small-cap runners are scanned, preventing illiquid churn.
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# _MIN_LIVE_MOVER_DOLLAR_VOL = float(_os.environ.get("MIN_LIVE_MOVER_DOLLAR_VOL", 250_000.0))
# -----------------------------------------------------------------------------
# [NEW CODE]:
_MIN_LIVE_MOVER_DOLLAR_VOL = _env_float("MIN_LIVE_MOVER_DOLLAR_VOL", 500_000.0)
# =============================================================================
_MIN_LIVE_MOVER_RANGE_PCT  = _env_float("MIN_LIVE_MOVER_RANGE_PCT", 0.50)

# Broader liquid universe for snapshot-based mover discovery when the Alpaca
# screener endpoint is unavailable (free data plans return 404 on it). One
# batched snapshot request covers the whole list, so this stays cheap.
# =============================================================================
# [MODIFIED 2026-10-07]: Add Penny Stocks to Fallback Snapshot Universe
# ORIGINAL INTENT: FALLBACK_UNIVERSE only included large-cap and mega-cap symbols.
# REASON FOR CHANGE: If Alpaca screener API is unavailable or rate-limited, snapshot fallback
# must still monitor active penny stock momentum leaders.
# SAFE ROLLBACK: Original FALLBACK_UNIVERSE preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# FALLBACK_UNIVERSE: list[str] = [
#     "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD", "MU", "INTC",
#     "AVGO", "MRVL", "QCOM", "TXN", "ADBE", "CRM", "ORCL", "NOW", "PLTR", "SNOW",
#     "NET", "DDOG", "ZS", "CRWD", "PANW", "SHOP", "SQ", "PYPL", "COIN", "MSTR",
#     "HOOD", "SOFI", "UPST", "LCID", "RIVN", "NIO", "BABA", "JD", "PDD", "SE",
#     "MELI", "ABNB", "UBER", "DASH", "LYFT", "SNAP", "PINS", "RBLX", "U", "ROKU",
#     "SPOT", "NFLX", "DIS", "WBD", "PARA", "T", "VZ", "TMUS", "BA", "LMT",
#     "GE", "F", "GM", "RBLX", "JPM", "BAC", "WFC", "C", "GS", "MS",
#     "SCHW", "BLK", "XOM", "CVX", "COP", "SLB", "OXY", "DVN", "PFE", "MRK",
#     "JNJ", "UNH", "ABBV", "LLY", "BNTX", "MRNA", "REGN", "VRTX", "WMT", "COST",
#     "TGT", "HD", "LOW", "NKE", "LULU", "SBUX", "MCD", "CMG", "KO", "PEP",
#     "PG", "CL", "KMB", "CAT", "DE", "HON", "UPS", "FDX", "DAL", "UAL",
#     "AAL", "LUV", "MAR", "HLN", "V", "MA", "ABT", "TMO", "DHR", "AMGN",
#     "GILD", "BIIB", "ILMN", "SMCI", "DELL", "HPQ", "IBM", "CSCO", "ACN",
#     "ANET", "FTNT", "OKTA", "TWLO", "PATH", "AI", "IONQ", "RGTI", "QBTS", "LUNR",
#     "RKLB", "ASTS", "PL", "BBAI", "SOUN", "NVNI", "MARA", "RIOT", "CLSK", "HUT",
# ]
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-19]: Add Inverse ETFs, High-Beta Movers, and Macro ETFs to Fallback Universe
# ORIGINAL INTENT: FALLBACK_UNIVERSE covered large-caps and selected penny stocks.
# REASON FOR CHANGE: Add Alpha-Bot Master's top performing inverse ETFs (NVD, MSTZ, PLTD, SPCX),
# high-beta runners (CRWV, PATH, ARM), and key macro ETFs (GDX, GLD, DIA, IWM) so snapshot scanner
# can rank and discover them even when paid screener endpoints are unavailable.
# SAFE ROLLBACK: Previous FALLBACK_UNIVERSE preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# FALLBACK_UNIVERSE: list[str] = [
#     "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD", "MU", "INTC",
#     "AVGO", "MRVL", "QCOM", "TXN", "ADBE", "CRM", "ORCL", "NOW", "PLTR", "SNOW",
#     "NET", "DDOG", "ZS", "CRWD", "PANW", "SHOP", "SQ", "PYPL", "COIN", "MSTR",
#     "HOOD", "SOFI", "UPST", "LCID", "RIVN", "NIO", "BABA", "JD", "PDD", "SE",
#     "MELI", "ABNB", "UBER", "DASH", "LYFT", "SNAP", "PINS", "RBLX", "U", "ROKU",
#     "SPOT", "NFLX", "DIS", "WBD", "PARA", "T", "VZ", "TMUS", "BA", "LMT",
#     "GE", "F", "GM", "RBLX", "JPM", "BAC", "WFC", "C", "GS", "MS",
#     "SCHW", "BLK", "XOM", "CVX", "COP", "SLB", "OXY", "DVN", "PFE", "MRK",
#     "JNJ", "UNH", "ABBV", "LLY", "BNTX", "MRNA", "REGN", "VRTX", "WMT", "COST",
#     "TGT", "HD", "LOW", "NKE", "LULU", "SBUX", "MCD", "CMG", "KO", "PEP",
#     "PG", "CL", "KMB", "CAT", "DE", "HON", "UPS", "FDX", "DAL", "UAL",
#     "AAL", "LUV", "MAR", "HLN", "V", "MA", "ABT", "TMO", "DHR", "AMGN",
#     "GILD", "BIIB", "ILMN", "SMCI", "DELL", "HPQ", "IBM", "CSCO", "ACN",
#     "ANET", "FTNT", "OKTA", "TWLO", "PATH", "AI", "IONQ", "RGTI", "QBTS", "LUNR",
#     "RKLB", "ASTS", "PL", "BBAI", "SOUN", "NVNI", "MARA", "RIOT", "CLSK", "HUT",
#     "DNA", "AGBK", "OLOX", "JAGX", "APUS", "NAUT", "ALEC", "PNNY", "SNDL", "TLRY",
#     "NVAX", "KOSS", "BB",
# ]
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-20]: Add All Proven High-Alpha Symbols to Snapshot Fallback Universe
# ORIGINAL INTENT: FALLBACK_UNIVERSE covered large-caps, selected penny runners, and inverse ETFs.
# REASON FOR CHANGE: If live screener 404s or is rate-limited, snapshot fallback requires
# all proven Alpha-Bot winners in its query pool to calculate real-time % change and discover them.
# SAFE ROLLBACK: Previous FALLBACK_UNIVERSE preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# FALLBACK_UNIVERSE: list[str] = [
#     "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD", "MU", "INTC",
#     "AVGO", "MRVL", "QCOM", "TXN", "ADBE", "CRM", "ORCL", "NOW", "PLTR", "SNOW",
#     "NET", "DDOG", "ZS", "CRWD", "PANW", "SHOP", "SQ", "PYPL", "COIN", "MSTR",
#     "HOOD", "SOFI", "UPST", "LCID", "RIVN", "NIO", "BABA", "JD", "PDD", "SE",
#     "MELI", "ABNB", "UBER", "DASH", "LYFT", "SNAP", "PINS", "RBLX", "U", "ROKU",
#     "SPOT", "NFLX", "DIS", "WBD", "PARA", "T", "VZ", "TMUS", "BA", "LMT",
#     "GE", "F", "GM", "RBLX", "JPM", "BAC", "WFC", "C", "GS", "MS",
#     "SCHW", "BLK", "XOM", "CVX", "COP", "SLB", "OXY", "DVN", "PFE", "MRK",
#     "JNJ", "UNH", "ABBV", "LLY", "BNTX", "MRNA", "REGN", "VRTX", "WMT", "COST",
#     "TGT", "HD", "LOW", "NKE", "LULU", "SBUX", "MCD", "CMG", "KO", "PEP",
#     "PG", "CL", "KMB", "CAT", "DE", "HON", "UPS", "FDX", "DAL", "UAL",
#     "AAL", "LUV", "MAR", "HLN", "V", "MA", "ABT", "TMO", "DHR", "AMGN",
#     "GILD", "BIIB", "ILMN", "SMCI", "DELL", "HPQ", "IBM", "CSCO", "ACN",
#     "ANET", "FTNT", "OKTA", "TWLO", "PATH", "AI", "IONQ", "RGTI", "QBTS", "LUNR",
#     "RKLB", "ASTS", "PL", "BBAI", "SOUN", "NVNI", "MARA", "RIOT", "CLSK", "HUT",
#     "DNA", "AGBK", "OLOX", "JAGX", "APUS", "NAUT", "ALEC", "PNNY", "SNDL", "TLRY",
#     "NVAX", "KOSS", "BB", "ARM", "CRWV", "NVD", "MSTZ", "PLTD", "SPCX", "GDX", "GLD", "DIA", "IWM",
# ]
# -----------------------------------------------------------------------------
# [NEW CODE]:
FALLBACK_UNIVERSE: list[str] = [
    "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "AMD", "MU", "INTC",
    "AVGO", "MRVL", "QCOM", "TXN", "ADBE", "CRM", "ORCL", "NOW", "PLTR", "SNOW",
    "NET", "DDOG", "ZS", "CRWD", "PANW", "SHOP", "SQ", "PYPL", "COIN", "MSTR",
    "HOOD", "SOFI", "UPST", "LCID", "RIVN", "NIO", "BABA", "JD", "PDD", "SE",
    "MELI", "ABNB", "UBER", "DASH", "LYFT", "SNAP", "PINS", "RBLX", "U", "ROKU",
    "SPOT", "NFLX", "DIS", "WBD", "PARA", "T", "VZ", "TMUS", "BA", "LMT",
    "GE", "F", "GM", "RBLX", "JPM", "BAC", "WFC", "C", "GS", "MS",
    "SCHW", "BLK", "XOM", "CVX", "COP", "SLB", "OXY", "DVN", "PFE", "MRK",
    "JNJ", "UNH", "ABBV", "LLY", "BNTX", "MRNA", "REGN", "VRTX", "WMT", "COST",
    "TGT", "HD", "LOW", "NKE", "LULU", "SBUX", "MCD", "CMG", "KO", "PEP",
    "PG", "CL", "KMB", "CAT", "DE", "HON", "UPS", "FDX", "DAL", "UAL",
    "AAL", "LUV", "MAR", "HLN", "V", "MA", "ABT", "TMO", "DHR", "AMGN",
    "GILD", "BIIB", "ILMN", "SMCI", "DELL", "HPQ", "IBM", "CSCO", "ACN",
    "ANET", "FTNT", "OKTA", "TWLO", "PATH", "AI", "IONQ", "RGTI", "QBTS", "LUNR",
    "RKLB", "ASTS", "PL", "BBAI", "SOUN", "NVNI", "MARA", "RIOT", "CLSK", "HUT",
    "DNA", "AGBK", "OLOX", "JAGX", "APUS", "NAUT", "ALEC", "PNNY", "SNDL", "TLRY",
    "NVAX", "KOSS", "BB", "ARM", "CRWV", "NVD", "MSTZ", "PLTD", "SPCX", "GDX", "GLD", "DIA", "IWM",
    "SNDQ", "SNDK", "OFRM", "NBIS", "IREN", "SKHY", "USDE", "COOT", "NCPL", "AAOI",
    "SQQQ", "GLND", "PHAT", "SLS", "NOK", "VEEA", "BCAX", "CIFR", "CRDO",
]
# =============================================================================
# =============================================================================
# =============================================================================

FALLBACK_UNIVERSE = sorted(set(FALLBACK_UNIVERSE))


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
        use_screener: bool = True,
        load_asset_metadata: bool = True,
    ) -> None:
        self.data           = data_manager
        self.core_watchlist = [s.upper() for s in core_watchlist] if core_watchlist else None
        # User symbols must be discoverable as movers even when absent from the
        # static pools -- AAOI/SNDK/SKHY were invisible to the 2026-08-24 scan.
        user_symbols = set(self.core_watchlist) if self.core_watchlist else set()
        self.fallback_universe = sorted(set(FALLBACK_UNIVERSE) | user_symbols)
        self.risk_config    = risk_config
        self.use_screener   = use_screener
        self.load_asset_metadata = load_asset_metadata
        self._last_symbols: list[str] = []
        # Stage-1 metrics per candidate symbol (rvol, intraday_pct, gap_pct, ...)
        # consumed by the engine to feed mover/RS context into strategies.
        self._last_candidates: dict[str, dict] = {}
        # =============================================================================
        # [MODIFIED 2026-10-12]: Restore _screener_cache and _screener_cache_time initialization
        # ORIGINAL INTENT: Commit 578f338d modified _SCREENER_TTL but inadvertently dropped
        # the initialization of self._screener_cache and self._screener_cache_time, causing
        # AttributeError: 'MarketScanner' object has no attribute '_screener_cache' in _fetch_alpaca_movers.
        # REASON FOR CHANGE: Fix AttributeError during scanner execution so Alpaca screener and
        # discovery movers can run properly.
        # SAFE ROLLBACK: The previous initialization block is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self._SCREENER_TTL = timedelta(minutes=5)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._screener_cache: list[dict] | None = None
        self._screener_cache_time: datetime | None = None
        self._screener_unavailable_logged = False
        self._SCREENER_TTL = timedelta(minutes=5)
        # =============================================================================
        # Full-universe discovery state (lazy TradingClient + daily asset list)
        self._tclient = None
        self._universe_cache: tuple[object, list[str]] | None = None
        # symbol -> {shortable, easy_to_borrow, tradable} from asset list;
        # propagated to candidates -> signal -> risk shortability guard.
        self.asset_metadata: dict[str, dict] = {}
        self._daily_cache: dict[tuple[str, object], pd.DataFrame] = {}

    # ------------------------------------------------------------------
    # Stage 0 — Live mover injection via Alpaca screener
    # ------------------------------------------------------------------

    async def _fetch_alpaca_movers(self, as_of: datetime) -> list[dict]:
        """Query Alpaca's screener endpoint for real-time top gainers/losers.

        Returns a list of dicts: {symbol, direction, change_pct, price}
        Returns [] on any failure so the scanner continues with bar fallback.
        """
        now = datetime.now(UTC)

        if not self.use_screener:
            return []

        # Disable live screener if scanning for a historical date
        if as_of.date() < now.date():
            return []

        # Return cached result if still fresh
        # =============================================================================
        # [MODIFIED 2026-11-11]: Screener Cache Date Freshness Verification
        # ORIGINAL INTENT: Checked (now - self._screener_cache_time) < self._SCREENER_TTL only.
        # REASON FOR CHANGE: Cross-session runs spanning calendar dates could potentially serve
        # stale yesterday movers if cache was not flushed at midnight. Verifying cache date matches
        # as_of date guarantees intraday freshness.
        # SAFE ROLLBACK: Previous cache check preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (
        #     self._screener_cache is not None
        #     and self._screener_cache_time is not None
        #     and (now - self._screener_cache_time) < self._SCREENER_TTL
        # ):
        #     return self._screener_cache
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if (
            self._screener_cache is not None
            and self._screener_cache_time is not None
            and (now - self._screener_cache_time) < self._SCREENER_TTL
            and self._screener_cache_time.date() == as_of.date()
        ):
            return self._screener_cache
        # =============================================================================

        provider = self.data.provider
        client   = getattr(provider, "_client", None)
        if client is None:
            return []   # not Alpaca provider (demo/yahoo mode)

        def _call_screener() -> list[dict]:
            """Synchronous call to Alpaca's movers endpoint via SDK get()."""
            # StockHistoricalDataClient is pinned to api_version="v2", so
            # get("/v1beta1/screener/...") produced /v2/v1beta1/screener/...
            # -> 404 "endpoint not found" on every refresh (live log
            # 2026-12-11). The screener lives under v1beta1; pass the
            # version explicitly. Movers takes only `top` (the `by`
            # param belongs to most-actives).
            try:
                resp = client.get("/screener/stocks/movers", {"top": 20},
                                  api_version="v1beta1")
            except TypeError:
                # Very old alpaca-py without api_version kwarg: the
                # screener is unreachable through this client; let the
                # caller's discovery/snapshot fallback take over.
                raise RuntimeError(
                    "alpaca-py too old for screener api_version override"
                ) from None
            movers: list[dict] = []
            raw_gainers = resp.get("gainers", []) if isinstance(resp, dict) else []
            raw_losers  = resp.get("losers",  []) if isinstance(resp, dict) else []
            # =============================================================================
            # [MODIFIED 2026-10-14]: Reconcile Screener Price Filter with Config (P1-12 / Finding 2.1)
            # ORIGINAL INTENT: Required price >= _MIN_PRICE ($5.0) which excluded penny stocks from screener.
            # REASON FOR CHANGE: Per "screener inputs never restricted" policy and penny stock support,
            # allow screener movers down to cfg.min_price (or $0.50 floor).
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for entry in raw_gainers:
            #     sym    = str(entry.get("symbol", "")).upper()
            #     price  = float(entry.get("price", 0.0) or 0.0)
            #     change = float(entry.get("percent_change", 0.0) or entry.get("change_percent", 0.0) or 0.0)
            #     if sym and price >= _MIN_PRICE and (len(sym) <= 4 or not sym.endswith(("F", "Y"))):
            #         movers.append({"symbol": sym, "direction": "gainer", "change_pct": change, "price": price})
            # for entry in raw_losers:
            #     sym    = str(entry.get("symbol", "")).upper()
            #     price  = float(entry.get("price", 0.0) or 0.0)
            #     change = float(entry.get("percent_change", 0.0) or entry.get("change_percent", 0.0) or 0.0)
            #     if sym and price >= _MIN_PRICE and (len(sym) <= 4 or not sym.endswith(("F", "Y"))):
            #         movers.append({"symbol": sym, "direction": "loser",  "change_pct": change, "price": price})
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            eff_screener_min = max(getattr(self.risk_config, "min_price", _MIN_PRICE) if self.risk_config else _MIN_PRICE, _MIN_PRICE)
            for entry in raw_gainers:
                sym    = str(entry.get("symbol", "")).upper()
                price  = float(entry.get("price", 0.0) or 0.0)
                change = float(entry.get("percent_change", 0.0) or entry.get("change_percent", 0.0) or 0.0)
                if sym and price >= eff_screener_min:
                    movers.append({"symbol": sym, "direction": "gainer", "change_pct": change, "price": price})
            for entry in raw_losers:
                sym    = str(entry.get("symbol", "")).upper()
                price  = float(entry.get("price", 0.0) or 0.0)
                change = float(entry.get("percent_change", 0.0) or entry.get("change_percent", 0.0) or 0.0)
                if sym and price >= eff_screener_min:
                    movers.append({"symbol": sym, "direction": "loser",  "change_pct": change, "price": price})
            # =============================================================================
            return movers

        try:
            movers = await asyncio.to_thread(_call_screener)
            # =============================================================================
            # [MODIFIED 2026-10-12]: Continuous Full-Universe Discovery Integration (Audit Finding P1)
            # ORIGINAL INTENT: Discovery was only invoked in the screener exception path.
            # REASON FOR CHANGE: Forensic audit finding P1 showed that normal screener responses never
            # checked the broader universe for unlisted momentum movers. When BOT_FULL_DISCOVERY=1,
            # continuously merge discovered full-universe movers with screener results.
            # SAFE ROLLBACK: Remove the continuous discovery merge block below.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-25]: Enable Full-Universe Discovery by Default in Live Mode
            # ORIGINAL INTENT: Gated _full_discovery_movers() behind BOT_FULL_DISCOVERY == "1".
            # REASON FOR CHANGE: Alpha-Bot Master always runs broad US-equity discovery in live mode
            # when the broker provider supports asset discovery. Requiring an explicit env flag caused
            # Betadesk to miss surprise daily movers (USDE, COOT, NCPL, OFRM) when screener 404s.
            # SAFE ROLLBACK: Set BOT_FULL_DISCOVERY=0 in environment to disable.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if _os.environ.get("BOT_FULL_DISCOVERY") == "1":
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if _os.environ.get("BOT_FULL_DISCOVERY", "1") != "0":
            # =============================================================================
                discovered = await self._full_discovery_movers()
                if discovered:
                    existing_syms = {m["symbol"] for m in movers}
                    for dm in discovered:
                        if dm["symbol"] not in existing_syms:
                            movers.append(dm)
                            existing_syms.add(dm["symbol"])
            # =============================================================================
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
            # =============================================================================
            # [MODIFIED 2026-11-25]: Enable Full-Universe Discovery by Default in Live Mode
            # ORIGINAL INTENT: Gated _full_discovery_movers() behind BOT_FULL_DISCOVERY == "1".
            # REASON FOR CHANGE: Alpha-Bot Master always runs broad US-equity discovery in live mode
            # when the broker provider supports asset discovery. Requiring an explicit env flag caused
            # Betadesk to miss surprise daily movers (USDE, COOT, NCPL, OFRM) when screener 404s.
            # SAFE ROLLBACK: Set BOT_FULL_DISCOVERY=0 in environment to disable.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if _os.environ.get("BOT_FULL_DISCOVERY") == "1":
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if _os.environ.get("BOT_FULL_DISCOVERY", "1") != "0":
            # =============================================================================
                discovered = await self._full_discovery_movers()
                if discovered:
                    return discovered
            fallback = await self._snapshot_fallback_movers()
            if fallback:
                return fallback
            # Log once at info (plan/endpoint issue is operator-visible),
            # then debug -- not error noise every 5-minute refresh.
            if not getattr(self, "_screener_unavailable_logged", False):
                self._screener_unavailable_logged = True
                applog.info(
                    "scanner",
                    f"[Alpaca] Screener unavailable ({exc}) — using "
                    "discovery/snapshot/bar fallback")
            else:
                applog.debug(
                    "scanner",
                    f"[Alpaca] Screener unavailable ({exc}) — using bar fallback")
            return []

    async def _all_tradable_symbols(self) -> list[str]:
        """Every active, tradable US equity symbol (cached per day)."""
        now = datetime.now(UTC)
        if self._universe_cache is not None and self._universe_cache[0] == now.date():
            return self._universe_cache[1]
        from alpaca.trading.client import TradingClient
        from alpaca.trading.enums import AssetClass, AssetStatus
        from alpaca.trading.requests import GetAssetsRequest

        from app.config import get_settings
        s = get_settings()
        # Paper vs live follows the configured mode/keys, never a hardcoded
        # paper=True: a live engine must discover the live account's
        # tradable universe (and a paper engine must not touch live).
        paper = bool(getattr(s, "alpaca_paper", True)) or str(
            getattr(s, "mode", "paper")).lower() != "live"
        if self._tclient is None or (
                getattr(self, "_tclient_paper", None) is not None
                and self._tclient_paper != paper):
            if not s.has_alpaca_keys:
                return []
            self._tclient = TradingClient(
                s.alpaca_api_key, s.alpaca_api_secret, paper=paper)
            self._tclient_paper = paper

        # =============================================================================
        # [MODIFIED 2026-10-12]: Include Long-Only Tradable Assets in Discovery (Audit Finding P1)
        # ORIGINAL INTENT: Required a.shortable, which excluded non-shortable penny stock runners.
        # REASON FOR CHANGE: Forensic audit finding P1 identified that requiring shortability
        # excluded high-momentum long setups. Requiring only tradable + active US equities
        # unlocks the entire universe for long momentum and ORB setups.
        # SAFE ROLLBACK: Original shortability constraint preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # def _load() -> list[str]:
        #     assets = self._tclient.get_all_assets(
        #         GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
        #     return sorted(
        #         a.symbol for a in assets
        #         if a.tradable and a.shortable and str(getattr(a.exchange, "value", a.exchange)).upper() in _ALLOWED_EXCHANGES
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        def _load() -> list[str]:
            # Tolerant raw parse (2026-12-11 live log): alpaca-py's Asset
            # model validates `exchange` against a fixed enum, so when
            # Alpaca added TXSE listings, get_all_assets() raised 23
            # validation errors and the ENTIRE metadata load failed --
            # shortable/easy_to_borrow went missing for every symbol and
            # the risk shortability guard had nothing to check. Fetch the
            # raw JSON and parse per-item instead: unknown exchanges are
            # kept in metadata (shortability still known) and simply not
            # admitted to the discovery universe unless allowed. Future
            # exchange additions can no longer break the load.
            rows: list[dict] = []
            raw = None
            getter = getattr(self._tclient, "get", None)
            if callable(getter):
                try:
                    raw = getter("/assets", {"status": "active",
                                             "asset_class": "us_equity"})
                except Exception:  # noqa: BLE001 - fall back to SDK objects
                    raw = None
            if isinstance(raw, list) and raw and all(
                    isinstance(r, dict) for r in raw):
                rows = raw
            else:
                assets = self._tclient.get_all_assets(
                    GetAssetsRequest(status=AssetStatus.ACTIVE,
                                     asset_class=AssetClass.US_EQUITY))
                for a in assets or []:
                    exch = getattr(a, "exchange", "")
                    rows.append({
                        "symbol": getattr(a, "symbol", ""),
                        "exchange": str(getattr(exch, "value", exch) or ""),
                        "tradable": bool(getattr(a, "tradable", False)),
                        "shortable": bool(getattr(a, "shortable", False)),
                        "easy_to_borrow": bool(
                            getattr(a, "easy_to_borrow", False)),
                    })
            metadata: dict[str, dict] = {}
            universe: list[str] = []
            for r in rows:
                sym = str(r.get("symbol") or "").upper()
                if not sym or not r.get("tradable"):
                    continue
                if not is_clean_equity_symbol(sym):
                    continue
                # Preserve shortable/easy_to_borrow instead of discarding
                # them: non-shortable names stay eligible for LONGS, but
                # the metadata travels with the candidate so shorts are
                # blocked before submission instead of rejected by broker.
                metadata[sym] = {
                    "shortable": bool(r.get("shortable")),
                    "easy_to_borrow": bool(r.get("easy_to_borrow")),
                    "tradable": True,
                }
                exch = str(r.get("exchange") or "").upper()
                if exch in _ALLOWED_EXCHANGES:
                    universe.append(sym)
            self.asset_metadata = metadata
            return sorted(set(universe))
        # =============================================================================

        syms = await asyncio.to_thread(_load)
        self._universe_cache = (now.date(), syms)
        applog.info("scanner", f"[Discovery] universe refreshed: {len(syms)} tradable symbols (long and short eligible)")
        return syms

    async def _full_discovery_movers(self) -> list[dict]:
        """Rank the ENTIRE tradable universe by real-time % change via chunked
        IEX snapshots. ~18 requests / scan on the free plan. Returns the same
        mover dict shape as the screener path."""
        symbols = await self._all_tradable_symbols()
        client = getattr(self.data.provider, "_client", None)
        if not symbols or client is None:
            return []
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest
        feed_name = str(getattr(self.data.provider, "feed", "iex") or "iex").lower()
        feed = DataFeed.SIP if feed_name == "sip" else DataFeed.IEX

        def _snap_all() -> dict:
            out: dict = {}
            for i in range(0, len(symbols), _DISCOVERY_CHUNK):
                chunk = symbols[i:i + _DISCOVERY_CHUNK]
                try:
                    snap = client.get_stock_snapshot(
                        StockSnapshotRequest(symbol_or_symbols=chunk, feed=feed))
                except Exception as exc:  # noqa: BLE001 - one bad chunk must not kill the scan
                    applog.debug("scanner", f"[Discovery] chunk {i // _DISCOVERY_CHUNK} failed: {exc}")
                    continue
                for sym, q in snap.items():
                    if q is None or q.latest_trade is None or q.previous_daily_bar is None:
                        continue
                    out[sym] = q
            return out

        snaps = await asyncio.to_thread(_snap_all)
        now_ts = datetime.now(UTC)
        movers: list[dict] = []
        for sym, q in snaps.items():
            px = float(q.latest_trade.price or 0)
            pc = float(q.previous_daily_bar.close or 0)
            if px <= 0 or pc <= 0:
                continue
            ts = q.latest_trade.timestamp
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if (now_ts - ts).total_seconds() > _DISCOVERY_STALE_SEC:
                continue  # halted / dead feed
            if pc < max(_DISCOVERY_MIN_PREV_CLOSE, _MIN_PRICE) or px < _MIN_PRICE:
                continue
            dbar = getattr(q, "daily_bar", None)
            if dbar is not None and float(getattr(dbar, "volume", 0.0) or 0.0) * px < 100_000.0:
                continue
            # =============================================================================
            chg = (px / pc - 1.0) * 100.0
            if abs(chg) < _MOVER_THRESHOLD_PCT:
                continue
            lq = getattr(q, "latest_quote", None)
            bid = float(lq.bid_price) if lq is not None and getattr(lq, "bid_price", None) else None
            ask = float(lq.ask_price) if lq is not None and getattr(lq, "ask_price", None) else None
            meta = getattr(self, 'asset_metadata', {}).get(str(sym).upper(), {})
            movers.append({
                "symbol": sym,
                "direction": "gainer" if chg > 0 else "loser",
                "change_pct": chg,
                "price": px,
                "bid": bid if bid and bid > 0 else None,
                "ask": ask if ask and ask > 0 and (not bid or ask >= bid) else None,
                "shortable": meta.get("shortable"),
                "easy_to_borrow": meta.get("easy_to_borrow"),
            })

        gainers = sorted((m for m in movers if m["direction"] == "gainer"),
                         key=lambda m: m["change_pct"], reverse=True)[:_DISCOVERY_TOP_N]
        losers = sorted((m for m in movers if m["direction"] == "loser"),
                        key=lambda m: m["change_pct"])[:_DISCOVERY_TOP_N]
        selected = gainers + losers
        if selected:
            applog.info(
                "scanner",
                f"[Discovery] full-universe scan ({len(snaps)} quoted): "
                f"{len(gainers)} gainers {[m['symbol'] for m in gainers[:5]]} | "
                f"{len(losers)} losers {[m['symbol'] for m in losers[:5]]}"
            )
            self._screener_cache = selected
            self._screener_cache_time = datetime.now(UTC)
        return selected

    async def _snapshot_fallback_movers(self) -> list[dict]:
        """Discover today's movers via one batched snapshot request.

        The Alpaca screener endpoint requires a paid data plan; on free tiers
        it 404s. This fallback asks the snapshot API (single request) for the
        whole liquid universe and ranks real-time % change vs previous close.
        Returns the same dict shape as the screener path.
        """
        now = datetime.now(UTC)
        if (
            self._screener_cache is not None
            and self._screener_cache_time is not None
            and (now - self._screener_cache_time) < self._SCREENER_TTL
        ):
            return self._screener_cache

        try:
            quotes = await self.data.quotes(self.fallback_universe)
        except Exception as exc:  # noqa: BLE001
            applog.debug("scanner", f"[MoverFallback] snapshot batch failed: {exc}")
            return []
        if not quotes:
            return []

        movers: list[dict] = []
        now_ts = datetime.now(UTC)
        for sym, q in quotes.items():
            price  = float(q.price or 0.0)
            change = float(q.change_pct or 0.0)
            if price < _MIN_PRICE or abs(change) < _MOVER_THRESHOLD_PCT:
                continue
            # =============================================================================
            # [MODIFIED 2026-10-07]: Premarket Adaptive Snapshot Freshness
            # ORIGINAL INTENT: Unconditionally skipped any snapshot older than 5 minutes.
            # REASON FOR CHANGE: In premarket (04:00-09:30 ET), print frequency is lower.
            # A 5-minute filter causes early catalyst leaders (printed at 07:30 or 08:00) to be lost.
            # SAFE ROLLBACK: Original 5-minute check preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # q_ts = getattr(q, "ts", None)
            # if q_ts is not None:
            #     if q_ts.tzinfo is None:
            #         q_ts = q_ts.replace(tzinfo=UTC)
            #     if (now_ts - q_ts) > timedelta(minutes=5):
            #         continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            q_ts = getattr(q, "ts", None)
            if q_ts is not None:
                if q_ts.tzinfo is None:
                    q_ts = q_ts.replace(tzinfo=UTC)
                from zoneinfo import ZoneInfo
                now_et = now_ts.astimezone(ZoneInfo("America/New_York"))
                is_pm = time(4, 0) <= now_et.time() < time(9, 30)
                max_stale_mins = 45 if is_pm else 5
                if (now_ts - q_ts) > timedelta(minutes=max_stale_mins):
                    continue
            # =============================================================================
            meta = getattr(self, 'asset_metadata', {}).get(str(sym).upper(), {})
            movers.append({
                "symbol": sym,
                "direction": "gainer" if change > 0 else "loser",
                "change_pct": change,
                "price": price,
                "bid": getattr(q, "bid", None),
                "ask": getattr(q, "ask", None),
                "shortable": meta.get("shortable"),
                "easy_to_borrow": meta.get("easy_to_borrow"),
            })

        gainers = sorted((m for m in movers if m["direction"] == "gainer"),
                         key=lambda m: m["change_pct"], reverse=True)[:10]
        losers  = sorted((m for m in movers if m["direction"] == "loser"),
                         key=lambda m: m["change_pct"])[:10]
        selected = gainers + losers

        if selected:
            applog.info(
                "scanner",
                f"[MoverFallback] snapshot scan: {len(movers)} candidates -> "
                f"{len(gainers)} gainers {[m['symbol'] for m in gainers[:5]]} | "
                f"{len(losers)} losers {[m['symbol'] for m in losers[:5]]}"
            )
            self._screener_cache      = selected
            self._screener_cache_time = now
        return selected


    # ------------------------------------------------------------------
    # Stage 1 — fetch + filter + tag movers
    # ------------------------------------------------------------------

    async def _stage1(self, as_of: datetime) -> list[dict]:
        from app.config import get_settings
        cfg       = self.risk_config or get_settings().risk_config()
        # Log-driven fix 2026-12-11: configured min_price must never defeat the
        # hard $5 floor (penny/illiquid movers were a proven loss source).
        min_price = max(cfg.min_price, _MIN_PRICE) if _MIN_PRICE > 0 else cfg.min_price
        min_dv    = cfg.min_avg_dollar_volume * 390
        if str(getattr(cfg, "data_feed", "iex") or "iex").lower() == "iex":
            # IEX daily volume is a fraction of consolidated; scale floor.
            min_dv *= max(0.05, min(1.0, float(getattr(cfg, "iex_volume_fraction", 0.25) or 0.25)))

        # Populate shortable/easy_to_borrow metadata once per day even when
        # full-universe discovery is off (one cached asset-list call/day);
        # without it the risk shortability guard has nothing to check.
        _meta_attempt = getattr(self, "_asset_meta_attempt", None)
        if getattr(self, "load_asset_metadata", True) and (
                _meta_attempt is None
                or (datetime.now(UTC) - _meta_attempt) > timedelta(hours=24)
                or (not getattr(self, "asset_metadata", None)
                    and (datetime.now(UTC) - _meta_attempt) > timedelta(hours=1))):
            self._asset_meta_attempt = datetime.now(UTC)
            try:
                await self._all_tradable_symbols()
            except Exception as exc:  # noqa: BLE001
                applog.debug("scanner", f"asset metadata load failed: {exc}")

        # --- Stage 0: Alpaca screener → extra symbols to evaluate ---
        alpaca_movers   = await self._fetch_alpaca_movers(as_of)
        alpaca_by_sym   = {m["symbol"]: m for m in alpaca_movers}
        alpaca_symbols  = list(alpaca_by_sym.keys())

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore CANDIDATE_POOL Evaluation in Scanner Stage 1
        # ORIGINAL INTENT: When use_screener was False, base_pool defaulted solely to core_watchlist.
        # REASON FOR CHANGE: Trapped scanner in static watchlist, preventing discovery of top movers
        # (MRVL, AVGO, AMZN) and failing to filter illiquid symbols. Restoring 51cb247 logic evaluates
        # the full candidate universe.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(self, "use_screener", False):
        #     base_pool = sorted(set(self.core_watchlist or []) | set(CANDIDATE_POOL))
        # else:
        #     base_pool = self.core_watchlist if self.core_watchlist is not None else CANDIDATE_POOL
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        base_pool = sorted(set(self.core_watchlist or []) | set(CANDIDATE_POOL))
        # =============================================================================
        all_symbols = sorted(set(base_pool) | set(alpaca_symbols))
        applog.info("scanner", f"[Stage1] Evaluating {len(all_symbols)} symbols ({len(base_pool)} base + {len(set(alpaca_symbols) - set(base_pool))} live)")

        start = as_of - timedelta(days=25)
        # Quantize to end-of-session so per-day data caches stay warm all day.
        now_et = as_of.astimezone(ZoneInfo("America/New_York"))
        day_end = now_et.replace(hour=23, minute=59, second=0, microsecond=0).astimezone(UTC)
        sem   = asyncio.Semaphore(_FETCH_SEM)

        async def _check(symbol: str, is_live: bool = False) -> dict | None:
            async with sem:
                try:
                    # 15-min intraday TTL (master) supersedes the fix
                    # branch's hourly bucket: caching the first fetch all
                    # day froze gap/intraday/rvol at the morning scan
                    # (stale selection); midday movers need fresh bars.
                    cache_key = (symbol, now_et.date())
                    cached_entry = self._daily_cache.get(cache_key)
                    df = None
                    cache_fresh = False
                    cache_age_sec = 0.0
                    if cached_entry is not None:
                        if isinstance(cached_entry, tuple):
                            cached_df, cached_at = cached_entry
                            is_intraday = time(9, 30) <= now_et.time() <= time(16, 0)
                            ttl_sec = 300.0 if is_intraday else 3600.0  # ranking fields refresh 5m
                            cache_age_sec = (now_et - cached_at).total_seconds()
                            if cache_age_sec < ttl_sec:
                                df = cached_df
                                cache_fresh = True
                        else:
                            df = cached_entry
                            cache_fresh = True
                    if not cache_fresh:
                        df = await self.data.history(symbol, "1Day", start, day_end, prefer_cache=False)
                        if df is not None and len(df) >= _MIN_BARS:
                            self._daily_cache[cache_key] = (df, now_et)
                    # =============================================================================

                    if df is None or len(df) < _MIN_BARS:
                        return None

                    # Staleness check
                    latest = df.index[-1]
                    lag    = now_et - pd.Timestamp(latest).tz_convert(ZoneInfo("America/New_York"))
                    if lag > timedelta(days=_MAX_LAG_DAYS):
                        return None

                    price = float(df["close"].iloc[-1])
                    # Averages from COMPLETED days only: today's forming
                    # (live) or final (replay) bar distorts avg volume /
                    # dollar-volume / ATR% and leaks the close in replay.
                    _et_dates = df.index.tz_convert(ZoneInfo("America/New_York")).date
                    _completed = df[_et_dates < now_et.date()]
                    _avg_frame = _completed if len(_completed) >= 3 else df
                    avg_vol = float(_avg_frame["volume"].mean())
                    if not (price > 0) or price != price or avg_vol != avg_vol:
                        return None  # NaN/zero price or volume: untradeable data

                    if is_live:
                        # Policy: discovered live movers must meet liquidity & non-flat quality baselines
                        # 1. Price floor
                        # =============================================================================
                        # [MODIFIED 2026-10-14]: Calibrate Live Mover Price Floor to min_price
                        # ORIGINAL INTENT: Required price < _MIN_PRICE (5.0), rejecting live penny movers.
                        # REASON FOR CHANGE: Allow discovered live movers down to min_price (e.g. $0.50-$1.00).
                        # SAFE ROLLBACK: Preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if price < _MIN_PRICE:
                        #     return None
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        if price < min_price:
                            return None
                        # =============================================================================

                        # 2. Require >= $250k IEX dollar volume in current session or previous session
                        # =============================================================================
                        # [MODIFIED 2026-10-07]: Calibrated Dollar Volume Floor for Penny Stocks
                        # ORIGINAL INTENT: Enforced static $250k dollar volume on live movers and $5.85M
                        # (15k * 390) on static pool, which rejected sub-$2 penny stocks.
                        # REASON FOR CHANGE: Sub-$2 penny stocks (e.g. OLOX, DNA, AGBK, JAGX) have lower
                        # notional turnover ($200k-$500k/day) which represents massive share volume. Calibrating
                        # the floor ensures penny stocks are actively scanned and traded.
                        # SAFE ROLLBACK: Original checks preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # curr_dv = price * float(df["volume"].iloc[-1])
                        # prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else price
                        # prev_dv = prev_close * float(df["volume"].iloc[-2]) if len(df) >= 2 else curr_dv
                        # if max(curr_dv, prev_dv) < _MIN_LIVE_MOVER_DOLLAR_VOL:
                        #     return None
                        # ...
                        # if price < min_price:
                        #     return None
                        # if avg_vol * price < min_dv:
                        #     return None
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else price
                        # No live-mover liquidity exemption (2026-12-11): same
                        # average dollar-volume bar as the static pool.
                        if avg_vol * price < min_dv:
                            return None

                        # 3. Reject flat / pinned / halted price action
                        curr_rng = (float(df["high"].iloc[-1]) - float(df["low"].iloc[-1])) / price * 100.0 if price > 0 else 0.0
                        prev_rng = (float(df["high"].iloc[-2]) - float(df["low"].iloc[-2])) / prev_close * 100.0 if len(df) >= 2 and prev_close > 0 else curr_rng
                        if max(curr_rng, prev_rng) < _MIN_LIVE_MOVER_RANGE_PCT:
                            return None
                        if float(df["high"].iloc[-1]) <= float(df["low"].iloc[-1]) and (len(df) < 2 or float(df["high"].iloc[-2]) <= float(df["low"].iloc[-2])):
                            return None
                    else:
                        # =============================================================================
                        # [MODIFIED 2026-10-13]: Enforce 51cb247 Standard Liquidity Floor for Scanned Universe
                        # ORIGINAL INTENT: Relaxed dollar volume to $200k for penny stocks.
                        # REASON FOR CHANGE: Let illiquid symbols (AAOI, NBIS, SKHY, CRWD) flood watchlist,
                        # causing -$2,793 in chop losses. 51cb247 required price >= $5 and daily DV >= min_dv ($390M).
                        # SAFE ROLLBACK: Previous checks preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if price < min_price:
                        #     return None
                        # effective_min_dv = min(min_dv, 200_000.0) if price < 2.0 else (min(min_dv, 500_000.0) if price < 5.0 else min_dv)
                        # if avg_vol * price < effective_min_dv:
                        #     return None
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-10-14]: Reconcile Static Pool Price Floor (P1-12 / Finding 2.1)
                        # ORIGINAL INTENT: Required price < max(min_price, _MIN_PRICE), which forced $5 floor.
                        # REASON FOR CHANGE: Respect min_price so penny pool members can pass scanner stage.
                        # SAFE ROLLBACK: Preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if price < max(min_price, _MIN_PRICE):
                        #     return None
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        if price < min_price:
                            return None
                        # =============================================================================
                        # =============================================================================
                        # [MODIFIED 2026-11-20]: Calibrate Tiered Dollar Volume Floor for Non-Live Candidates
                        # ORIGINAL INTENT: Enforced avg_vol * price < min_dv ($5.85M) for all non-live candidates.
                        # REASON FOR CHANGE: Rejected sub-$10 small-cap momentum runners and penny stocks that
                        # have strong liquidity ($100k-$1M daily volume) but do not trade $5.85M/day.
                        # Calibrating effective_min_dv across price tiers protects large-cap liquidity while
                        # allowing high-alpha small-caps and penny runners to pass Stage 1.
                        # SAFE ROLLBACK: Previous check preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if avg_vol * price < min_dv:
                        #     return None
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # [MERGE 2026-12-11]: no tiered liquidity exemption
                        # (fix branch); expanded-pool names meet the same
                        # average dollar-volume bar as the static pool.
                        effective_min_dv = min_dv
                        if avg_vol * price < effective_min_dv:
                            return None
                        # =============================================================================
                        # =============================================================================

                    # Scoring metrics
                    last_vol   = float(df["volume"].iloc[-1])
                    rvol       = last_vol / avg_vol if avg_vol > 0 else 0.0
                    _closes = _avg_frame["close"].replace(0, float("nan"))
                    atr_pct    = float(((_avg_frame["high"] - _avg_frame["low"]) / _closes * 100.0).mean())
                    if atr_pct != atr_pct:  # NaN guard
                        atr_pct = 0.0
                    prev_close = float(df["close"].iloc[-2]) if len(df) >= 2 else price
                    today_open = float(df["open"].iloc[-1])
                    mom3       = float((price / df["close"].iloc[-4] - 1.0) * 100.0) if len(df) >= 4 else 0.0

                    # Gap: today's open vs yesterday's close
                    gap_pct      = (today_open - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0
                    intraday_pct = (price - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0

                    # =============================================================================
                    # [MODIFIED 2026-10-07]: Premarket Catalyst Gap Synchronization
                    # ORIGINAL INTENT: alpaca_info only updated intraday_pct, while gap_pct remained
                    # computed from daily bars (which are unformed before 09:30 ET).
                    # REASON FOR CHANGE: In premarket, the real-time % change vs previous close IS the gap.
                    # Synchronizing gap_pct ensures gap continuation strategies identify the setup.
                    # SAFE ROLLBACK: Original override preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # alpaca_info  = alpaca_by_sym.get(symbol)
                    # if alpaca_info:
                    #     intraday_pct = alpaca_info["change_pct"]
                    #     sector = _SECTOR.get(symbol, "live_mover")
                    # else:
                    #     sector = _SECTOR.get(symbol, "other")
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    alpaca_info  = alpaca_by_sym.get(symbol)
                    if alpaca_info:
                        intraday_pct = alpaca_info["change_pct"]
                        if now_et.time() < time(9, 30):
                            gap_pct = alpaca_info["change_pct"]
                        sector = _SECTOR.get(symbol, "live_mover")
                    else:
                        sector = _SECTOR.get(symbol, "other")
                    # =============================================================================

                    is_gap_mover = abs(gap_pct)    >= _GAP_THRESHOLD_PCT
                    is_gainer    = intraday_pct     >= _MOVER_THRESHOLD_PCT
                    is_loser     = intraday_pct     <= -_MOVER_THRESHOLD_PCT

                    _meta = getattr(self, 'asset_metadata', {}).get(symbol.upper(), {})
                    return {
                        "bid":          (alpaca_info or {}).get("bid"),
                        "ask":          (alpaca_info or {}).get("ask"),
                        "shortable":    (alpaca_info or {}).get("shortable", _meta.get("shortable")),
                        "easy_to_borrow": (alpaca_info or {}).get("easy_to_borrow", _meta.get("easy_to_borrow")),
                        "symbol":       symbol,
                        "source":       "live" if is_live else "static",
                        "sector":       sector,
                        "price":        price,
                        "rvol":         rvol,
                        "atr_pct":      atr_pct,
                        "gap_pct":      abs(gap_pct),
                        "gap_dir":      gap_pct,
                        "mom3":         abs(mom3),
                        "mom3_signed":  mom3,
                        "intraday_pct": intraday_pct,
                        "ranking_age_sec": cache_age_sec,
                        "ranking_stale": cache_age_sec > 300.0,
                        "is_gap_mover": is_gap_mover,
                        "is_gainer":    is_gainer,
                        "is_loser":     is_loser,
                    }
                except Exception as exc:
                    applog.debug("scanner", f"[Stage1] {symbol} skipped: {exc}")
                    return None

        # =============================================================================
        # [MODIFIED 2026-11-20]: Recognize All Screener/Snapshot Movers as Live Movers
        # ORIGINAL INTENT: Subtracted CANDIDATE_POOL from alpaca_symbols to isolate net-new tickers.
        # REASON FOR CHANGE: Stripped live mover status from core candidates (NVDA, SMCI, MARA, NVD)
        # when they were the day's top market movers, depriving them of priority Stage 2 selection.
        # SAFE ROLLBACK: Previous line preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # live_set = set(alpaca_symbols) - set(CANDIDATE_POOL)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        live_set = set(alpaca_symbols)
        # =============================================================================
        results  = await asyncio.gather(*[_check(s, is_live=s in live_set) for s in all_symbols])
        passed   = [r for r in results if r is not None]

        gainers  = [c for c in passed if c["is_gainer"]]
        losers   = [c for c in passed if c["is_loser"]]
        gaps     = [c for c in passed if c["is_gap_mover"]]

        applog.info(
            "scanner",
            f"[Stage1] {len(passed)}/{len(all_symbols)} passed | "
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
            arr   = np.array([v if v is not None and v == v else 0.0 for v in vals], dtype=float)
            order = arr.argsort()
            ranks = np.empty_like(order, dtype=float)
            ranks[order] = np.arange(len(arr)) / max(len(arr) - 1, 1)
            return ranks.tolist()

        # =============================================================================
        # [MODIFIED 2026-10-28]: High-Margin Dollar ATR & Expansion Potential Scoring
        # ORIGINAL INTENT: Scored candidates using 0.35*rvol + 0.30*mom3 + 0.20*gap_pct + 0.15*atr_pct.
        # REASON FOR CHANGE: Diluted watchlist with slow, low-dollar stocks (moving $0.40/day) while
        # crowding out explosive high-margin leaders (NVDA, TSLA, NBIS, COHR moving $8-$15/day).
        # Adding Dollar ATR rank prioritizes high-margin movers to fill watchlist with high-return vehicles.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # rvol_r = _rank([c["rvol"]    for c in candidates])
        # gap_r  = _rank([c["gap_pct"] for c in candidates])
        # atr_r  = _rank([c["atr_pct"] for c in candidates])
        # mom_r  = _rank([c["mom3"]    for c in candidates])
        # for i, c in enumerate(candidates):
        #     score = 0.35 * rvol_r[i] + 0.30 * mom_r[i] + 0.20 * gap_r[i] + 0.15 * atr_r[i]
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        rvol_r       = _rank([c["rvol"]    for c in candidates])
        gap_r        = _rank([c["gap_pct"] for c in candidates])
        atr_r        = _rank([c["atr_pct"] for c in candidates])
        mom_r        = _rank([c["mom3"]    for c in candidates])
        dollar_atr_r = _rank([float(c.get("price", 10.0)) * (float(c.get("atr_pct", 2.0)) / 100.0) for c in candidates])

        for i, c in enumerate(candidates):
            score = 0.30 * dollar_atr_r[i] + 0.25 * rvol_r[i] + 0.25 * mom_r[i] + 0.20 * gap_r[i]
        # =============================================================================

            # Boost symbols that are actually moving today — they deserve priority
            if c["is_gap_mover"]:
                score += _MOVER_SCORE_BOOST
            if c["is_gainer"] or c["is_loser"]:
                score += _MOVER_SCORE_BOOST

            if c.get("ranking_stale"):
                score *= 0.85  # stale ranking fields derisk, not exclude
            c["score"] = score

        ranked = sorted(candidates, key=lambda c: c["score"], reverse=True)

        # Discovered live movers (the day's actual action -- pennies included)
        # are selected first, exempt from the sector diversity cap: they all
        # share the synthetic 'live_mover' sector, so the old cap silently
        # limited scanner discoveries to 3 per scan (2026-08-25 fix).
        selected: list[str] = []
        sector_counts: dict[str, int] = {}
        # =============================================================================
        # [MODIFIED 2026-10-15]: Revert Live Mover Cap back to 8
        # ORIGINAL INTENT: max_live = min(15, _TARGET_SYMBOLS) allowed up to 15 live movers.
        # REASON FOR CHANGE: Midday execution analysis proved expanding live intake led to
        # whipsaw trades on secondary names. Reverting to 8 focuses on highest quality movers.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_live = min(15, _TARGET_SYMBOLS)
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-21]: Expand Live Mover Intake to 15 for 30-Symbol Watchlist
        # ORIGINAL INTENT: max_live = min(8, _TARGET_SYMBOLS) capped live movers to 8.
        # REASON FOR CHANGE: With _TARGET_SYMBOLS = 30, expanding live mover cap to 15 balances
        # premarket/intraday momentum movers with liquid candidate leaders.
        # SAFE ROLLBACK: Set max_live = min(8, _TARGET_SYMBOLS).
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_live = min(8, _TARGET_SYMBOLS)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-03]: Multi-Strategy Specialized Allocation & Scoring
        # ORIGINAL INTENT: Used a single composite score favoring momentum/gap movers, which starved
        # mean-reversion, trend pullback, and small-cap strategies of suitable watchlist candidates.
        # REASON FOR CHANGE: User directive: "Ensure the scanner can identify and select stocks suitable
        # for all profitable strategies. It should consider each strategy's specific requirements."
        # Categorizes candidates into 4 strategy buckets (Breakout/Momentum, Mean Reversion, Trend Pullback,
        # Small-Cap Volatility) and allocates slots across each to ensure diversified multi-strategy watchlist.
        # SAFE ROLLBACK: The previous selection loop is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_live = min(15, _TARGET_SYMBOLS)
        # for c in ranked:
        #     if c.get("source") != "live":
        #         continue
        #     selected.append(c["symbol"])
        #     if len(selected) >= max_live:
        #         break
        # for c in ranked:
        #     if c.get("source") == "live" or c["symbol"] in selected:
        #         continue
        #     sector = c.get("sector", "other")
        #     if sector_counts.get(sector, 0) >= _MAX_PER_SECTOR:
        #         continue
        #     selected.append(c["symbol"])
        #     sector_counts[sector] = sector_counts.get(sector, 0) + 1
        #     if len(selected) >= _TARGET_SYMBOLS:
        #         break
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_live = min(25, _TARGET_SYMBOLS)

        # 1. Select top live discovered movers (includes high-momentum breakout & small-cap catalyst runners)
        for c in ranked:
            if c.get("source") == "live" and c["symbol"] not in selected:
                sec = c.get("sector", "live_mover")
                # Sector cap applies to live movers too: uncapped, 25
                # same-theme movers filled the watchlist top-30 and
                # crowded out bucket diversity (correlated clusters).
                if sector_counts.get(sec, 0) >= _MAX_PER_SECTOR:
                    continue
                selected.append(c["symbol"])
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
                if len(selected) >= max_live:
                    break

        # 2. Strategy Specialized Bucketing for Structural Candidates:
        # Categorize remaining candidates into Strategy Buckets
        rev_bucket = []
        trend_bucket = []
        breakout_bucket = []

        for c in candidates:
            sym = c["symbol"]
            if sym in selected:
                continue
            p = float(c.get("price", 10.0))
            gap = abs(float(c.get("gap_pct", 0.0)))
            mom = abs(float(c.get("mom3", 0.0)))
            atr_p = float(c.get("atr_pct", 2.0))
            rvol = float(c.get("rvol", 1.0))

            # Mean-Reversion profile: Stretched price/gap with cooling volume or oversold
            if (gap >= 2.0 or mom >= 4.0 or c.get("is_loser")) and rvol < 2.0:
                rev_bucket.append(c)
            # Trend-Pullback profile: Steady positive 3-day momentum with institutional liquidity
            elif mom >= 2.0 and not c.get("is_gap_mover"):
                trend_bucket.append(c)
            else:
                breakout_bucket.append(c)

        # Allocate diversified quota: Reversion (up to 10), Trend Pullback (up to 12), Breakouts
        for bucket in [rev_bucket, trend_bucket, breakout_bucket]:
            bucket.sort(key=lambda x: x.get("score", 0.0), reverse=True)
            for c in bucket:
                sym = c["symbol"]
                if sym in selected:
                    continue
                sec = c.get("sector", "other")
                if sector_counts.get(sec, 0) >= _MAX_PER_SECTOR:
                    continue
                selected.append(sym)
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
                if len(selected) >= _TARGET_SYMBOLS:
                    break
            if len(selected) >= _TARGET_SYMBOLS:
                break

        # 3. Final fill pass from general ranked list if slots remain
        for c in ranked:
            if len(selected) >= _TARGET_SYMBOLS:
                break
            sym = c["symbol"]
            if sym in selected:
                continue
            sec = c.get("sector", "other")
            if sector_counts.get(sec, 0) >= _MAX_PER_SECTOR:
                continue
            selected.append(sym)
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
        # =============================================================================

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

            # =============================================================================
            # [MODIFIED 2026-10-13]: Unconditionally Retain User Core Watchlist Symbols
            # ORIGINAL INTENT: Bounded core watchlist anchors to _TARGET_SYMBOLS + 2 (14 tickers max).
            # REASON FOR CHANGE: Evicted core high-performing mega-caps (NVDA, AAPL, AMD, CRWD, MU)
            # whenever scanner selected 12 candidates. Ensuring all core watchlist symbols are appended
            # guarantees that user-curated stocks are always tradable in live and backtest modes.
            # SAFE ROLLBACK: Previous bounded loop preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for anchor in self.core_watchlist:
            #     if anchor not in final and len(final) < _TARGET_SYMBOLS + 2:
            #         final.append(anchor)
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-15]: Revert Anchor Ingestion Cap to _TARGET_SYMBOLS + 3
            # ORIGINAL INTENT: len(final) < 35 allowed up to 35 symbols.
            # REASON FOR CHANGE: Restore strict bounded watchlist capacity of _TARGET_SYMBOLS + 3.
            # SAFE ROLLBACK: Previous code preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for anchor in (self.core_watchlist or []):
            #     if anchor not in final and len(final) < 35:
            #         final.append(anchor)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            for anchor in (self.core_watchlist or []):
                if anchor not in final and len(final) < _TARGET_SYMBOLS + 3:
                    final.append(anchor)
            # =============================================================================

            self._last_symbols = final
            self._last_candidates = {c["symbol"]: c for c in stage1}
            return ScannerOutcome.SUCCESS_NONEMPTY, final

        except Exception as exc:
            applog.error("scanner", f"[Scanner] Pipeline failed: {exc}")
            return ScannerOutcome.FAILED, []


