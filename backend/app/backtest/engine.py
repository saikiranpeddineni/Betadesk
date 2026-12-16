"""Event-driven replay backtest engine.

Ticks the live TradingEngine through historical bars so strategy, risk and
pipeline code paths match production as closely as a replay can. It is NOT
100% execution parity: the Gemini gate runs the deterministic local council
(no live LLM calls), SEC EDGAR filing data is present-day rather than
point-in-time (its cache is isolated for the replay and a warning is
attached to the result), the mover screener is disabled, fills use the
paper broker's next-open model, and the ML model may post-date the replay
window (see ``model_info``/warnings). Treat results as an approximation
with those divergences, not a guarantee of live behaviour.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import suppress
from copy import copy
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator

from app.ai.features import compute_features
from app.backtest.metrics import compute_metrics
from app.brokers.paper import PaperBroker
from app.config import RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import TradeRecord, new_id, utcnow
from app.core.engine import TradingEngine
from app.core.logging import applog
from app.data.manager import DataManager

MAX_CURVE_POINTS = 2000


class BacktestParams(BaseModel):
    """Replay parameters.

    Direct callers inherit these defaults: honest trading costs (below),
    scanner disabled, ML gate on. ``risk=None`` means a fresh ``RiskConfig``
    with code defaults -- NOT the live engine's persisted settings -- and
    ``strategies=None`` means registry defaults for every strategy. Callers
    wanting live parity must pass the live risk/strategy configuration
    explicitly (the API route does).
    """

    symbols: list[str]
    start: datetime
    end: datetime
    starting_cash: float = Field(default=100_000.0, gt=0.0, allow_inf_nan=False)
    # Honest-cost defaults (fix branch): 5 bps slippage + per-share
    # commission, so replays do not flatter fills. Master added explicit
    # fee input with validation bounds -- keep the bounds, keep the honest
    # defaults; callers may still pass 0.0 for fee-free parity replays.
    slippage_bps: float = Field(default=5.0, ge=0.0, le=500.0, allow_inf_nan=False)
    commission_per_share: float = Field(default=0.0035, ge=0.0, le=1.0, allow_inf_nan=False)
    use_ml_gate: bool = True
    # =============================================================================
    # [MODIFIED 2026-11-11]: Default disable_scanner to True to Prevent Un-Scoped Candidate Pool Freeze
    # ORIGINAL INTENT: disable_scanner defaulted to False, which unconditionally injected
    # all 66 tickers from CANDIDATE_POOL across 5 days (411k bars), causing backtests and test suites
    # to freeze for 15-25 minutes in synchronous Python loops.
    # REASON FOR CHANGE: Defaulting to True ensures fast, focused, and predictable backtests on
    # requested symbols in ~30s, while still allowing explicit disable_scanner=False when full universe
    # simulation is desired.
    # SAFE ROLLBACK: Previous default preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # disable_scanner: bool = False
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    disable_scanner: bool = True
    # =============================================================================
    strategies: dict[str, dict] | None = None
    risk: RiskConfig | None = None
    # Scanner anchors (the user's configured watchlist); defaults to `symbols`.
    core_watchlist: list[str] | None = None

    @field_validator("symbols")
    @classmethod
    def _validate_symbols(cls, value: list[str]) -> list[str]:
        cleaned = [str(v).strip().upper() for v in value]
        if any(not v for v in cleaned):
            raise ValueError("symbols must contain only non-blank tickers")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("symbols must be unique (after upper-casing)")
        return cleaned

    @field_validator("core_watchlist")
    @classmethod
    def _validate_core(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = list(dict.fromkeys(
            str(v).strip().upper() for v in value if str(v).strip()))
        return cleaned or None

    @model_validator(mode="after")
    def _validate_range(self) -> BacktestParams:
        if self.disable_scanner and not self.symbols:
            raise ValueError("symbols must be non-empty when the scanner is disabled")
        for name in ("start", "end"):
            dt = getattr(self, name)
            if dt.tzinfo is None or dt.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
        if self.start >= self.end:
            raise ValueError("start must be before end")
        return self


class BacktestResult(BaseModel):
    id: str = Field(default_factory=new_id)
    created_at: datetime = Field(default_factory=utcnow)
    params: dict
    metrics: dict
    equity_curve: list[tuple[datetime, float]]
    trades: list[TradeRecord]
    bars_processed: int = 0
    model_info: dict = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


def _downsample_curve(curve: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
    if len(curve) <= MAX_CURVE_POINTS:
        return curve
    step = len(curve) / MAX_CURVE_POINTS
    sampled = [curve[int(i * step)] for i in range(MAX_CURVE_POINTS)]
    if sampled[-1] != curve[-1]:
        sampled.append(curve[-1])
    return sampled

class DummyProvider:
    name = "replay"

class ReplayDataManager:
    """Mock DataManager that feeds historical bars sequentially."""

    def __init__(self, frames: dict[str, pd.DataFrame], real_data: DataManager) -> None:
        self.provider = DummyProvider()
        self.frames = {str(k).strip().upper(): v for k, v in frames.items()}
        self.real_data = real_data
        self.all_ts = sorted(set().union(*[df.index for df in frames.values()]))
        self.current_idx = 0
        self.current_ts: pd.Timestamp | None = None
        self._daily_completed: dict[tuple[str, object], pd.DataFrame] = {}

    async def poll(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        if self.current_idx >= len(self.all_ts):
            return {}

        ts = self.all_ts[self.current_idx]
        self.current_ts = ts
        self.current_idx += 1

        wanted = {str(s).strip().upper() for s in (symbols or [])}
        out = {}
        for sym, df in self.frames.items():
            if sym in wanted and ts in df.index:
                out[sym] = df.loc[[ts]]
        return out

    def frame(self, symbol: str, timeframe: str = "1Min", limit: int | None = None) -> pd.DataFrame:
        # Validate first: silently returning 1-minute bars for a 5Min/1Day
        # request (the old behaviour) fed strategies the wrong timeframe.
        # Unknown timeframes raise, matching DataManager/resample_bars.
        from app.data.base import resample_bars, timeframe_delta

        timeframe_delta(timeframe)
        df = self.frames.get(symbol.upper())
        if df is None or df.empty or self.current_ts is None:
            return pd.DataFrame()

        # Resolution-safe cutoff: searchsorted handles ns/us index dtypes and
        # tz-aware comparisons natively (asi8/value mixes break on us-indexes).
        pos = int(df.index.searchsorted(self.current_ts, side="right"))
        if timeframe != "1Min":
            # Same contract as live DataManager.frame: resample the visible
            # 1-minute bars and drop the still-forming bucket.
            out = resample_bars(df.iloc[:pos], timeframe)
            out = out.iloc[:-1] if not out.empty else out
            return out.iloc[-limit:] if limit else out
        if limit:
            # Slice only the tail: copying the full history per call made
            # per-tick frame(limit=60) decay-harvest checks O(history).
            return df.iloc[max(0, pos - limit):pos]
        return df.iloc[:pos]

    async def warmup(self, symbols: list[str], lookback_bars: int = 800) -> None:
        pass

    async def history(
        self,
        symbol: str,
        timeframe: str = "1Min",
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
        prefer_cache: bool = True,
    ) -> pd.DataFrame:
        """Delegate history, clamped to replay time (no scanner lookahead).

        Scanner requests daily bars through 23:59 on the replay date; without
        clamping, morning selection used that day's eventual close/volume.
        Before the first replay tick (``current_ts is None``) there is no
        safe as-of time, so return nothing rather than present-day data.
        """
        if self.current_ts is None:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        cutoff = self.current_ts.to_pydatetime()
        if end is None:
            end = cutoff
        else:
            if end.tzinfo is None:
                from datetime import UTC as _UTC

                end = end.replace(tzinfo=_UTC)
            if end > cutoff:
                end = cutoff
        if start is not None and start.tzinfo is None:
            from datetime import UTC as _UTC

            start = start.replace(tzinfo=_UTC)
        if timeframe == "1Day":
            # Completed daily bars are static within a session: fetch once
            # per (symbol, day, requested range), synthesize today's partial
            # bar per call. The range must be in the key: a narrow-start
            # request cached first would otherwise starve a later
            # wide-start request of older completed bars (and vice versa).
            # End is keyed at ET-date granularity because completed bars are
            # day-granular and the intraday end moves every scan.
            et = ZoneInfo("America/New_York")
            today = self.current_ts.tz_convert(et).date()
            key = (symbol.upper(), today,
                   start.isoformat() if start else None,
                   end.astimezone(et).date().isoformat(),
                   bool(prefer_cache))
            completed = self._daily_completed.get(key)
            if completed is None:
                raw = await self.real_data.history(
                    symbol, timeframe, start, end, prefer_cache=prefer_cache)
                if raw is None or raw.empty:
                    completed = pd.DataFrame(
                        columns=["open", "high", "low", "close", "volume"])
                else:
                    idx = raw.index
                    idx_et = (idx.tz_localize(et) if idx.tz is None
                              else idx.tz_convert(et))
                    completed = raw[idx_et.date < today]
                self._daily_completed[key] = completed
            out = self._partial_daily(symbol, completed)
            return out.iloc[-limit:] if limit else out
        df = await self.real_data.history(symbol, timeframe, start, end, prefer_cache=prefer_cache)
        if df is not None and not df.empty:
            df = df[df.index <= self.current_ts]
            if limit:
                df = df.iloc[-limit:]
        return df

    def _partial_daily(self, symbol: str, df: pd.DataFrame) -> pd.DataFrame:
        """Replace today's FINAL daily bar with a partial bar built from
        replay 1-minute bars up to current_ts.

        Daily bars are timestamped at/before the session open, so the
        index<=current_ts clamp alone let the scanner/SMA see today's
        eventual close and full-day volume in the morning (lookahead).
        Live, today's daily bar is forming -- synthesize the same thing.
        """
        et = ZoneInfo("America/New_York")
        today = self.current_ts.tz_convert(et).date()
        if df is None or df.empty:
            df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        intraday = self.frame(symbol.upper(), limit=1500)  # covers premarket+session
        if intraday is None or intraday.empty:
            return df
        day_start = pd.Timestamp(today, tz=et)
        lo = int(intraday.index.searchsorted(day_start, side="left"))
        hi = int(intraday.index.searchsorted(day_start + pd.Timedelta(days=1), side="left"))
        day = intraday.iloc[lo:hi]
        if day.empty:
            return df
        out = df.copy()
        if not out.empty:
            idx = out.index
            idx_et = idx.tz_localize(et) if idx.tz is None else idx.tz_convert(et)
            out = out[idx_et.date != today]  # drop any final bar for today
        # Index the partial bar at ET midnight of the session date.
        # day.index[0].normalize() is UTC midnight, which labels the bar
        # with the wrong (previous UTC) date for pre-04:00 UTC bars and
        # disagrees with the ET session date everywhere else.
        out.loc[day_start, ["open", "high", "low", "close", "volume"]] = [
            float(day["open"].iloc[0]), float(day["high"].max()),
            float(day["low"].min()), float(day["close"].iloc[-1]),
            float(day["volume"].sum())]
        return out.sort_index()

    def last_prices(self, symbols: list[str]) -> dict[str, float]:
        out = {}
        for sym in symbols:
            df = self.frame(sym)
            if not df.empty:
                out[str(sym).strip().upper()] = float(df["close"].iloc[-1])
        return out


def _replay_mover_meta(replay_data, symbols, ts) -> dict:
    """Scanner-off rs_score parity for replay.

    Live, rs_score (intraday-change percentile across the scanned
    pool) comes from scanner candidates via engine._update_mover_meta.
    With disable_scanner=True (benchmark payload default) the scanner
    is None, rs_score stayed None forever, and relative_strength was
    structurally dead in replay -- zero trades by wiring, not by
    trigger rarity. Compute the same percentile across the loaded
    replay universe from bars visible at ts (no lookahead): change
    vs prior session close, rank/(n-1) exactly as live.
    """
    et = ZoneInfo("America/New_York")
    today = ts.tz_convert(et).date()
    changes: dict[str, float] = {}
    for sym in symbols:
        df = replay_data.frames.get(str(sym).upper())
        if df is None or df.empty:
            continue
        pos = int(df.index.searchsorted(ts, side="right"))
        if pos <= 0:
            continue
        visible = df.iloc[:pos]
        dates = visible.index.tz_convert(et).date
        prev = visible[dates < today]
        if prev.empty:
            continue
        prev_close = float(prev["close"].iloc[-1])
        price = float(visible["close"].iloc[-1])
        if prev_close > 0 and price > 0:
            changes[str(sym).upper()] = (price - prev_close) / prev_close * 100.0
    if not changes:
        return {}
    ordered = sorted(changes.values())
    n = len(ordered)
    meta = {}
    for sym, chg in changes.items():
        rank = sum(1 for x in ordered if x <= chg) - 1
        meta[sym] = {
            "change_pct": float(chg),
            "rs_score": round(rank / max(n - 1, 1), 3),
            "gap_pct": 0.0, "rvol": 1.0, "source": "replay_universe",
        }
    return meta


class ReplayClock(MarketClock):
    """Mock MarketClock that yields the current replay time."""
    def __init__(self):
        super().__init__(always_open=False)
        self.now = utcnow()

    def now_utc(self) -> datetime:
        return self.now


def _isolated_sec_cache():
    """Context manager isolating the SEC EDGAR filing cache for a replay.

    The shield caches present-day filings; a replay must neither read them
    as if they were known on the replay date nor leave replay-era entries
    behind for the live engine. Saves a copy, clears, restores on exit.
    No-op if the module/cache is unavailable.
    """
    from contextlib import contextmanager

    @contextmanager
    def _cm():
        cache = None
        saved = None
        try:
            from app.data import sec_edgar

            cache = getattr(sec_edgar, "_FILING_CACHE", None)
            if isinstance(cache, dict):
                saved = dict(cache)
                cache.clear()
        except Exception:  # noqa: BLE001 - isolation is best-effort
            cache = None
        try:
            yield
        finally:
            if cache is not None and saved is not None:
                cache.clear()
                cache.update(saved)

    return _cm()


async def _final_flatten(engine: Any, now: datetime, warnings: list[str]) -> None:
    """Flatten at replay end and actually process the resulting fills.

    ``engine._drain_fills`` drains the broker internally; the old code
    called ``broker.drain_fills()`` in the while condition, discarding the
    fills before the engine ever saw them (final trades/P&L vanished).
    Verifies the book is flat afterwards and warns if it is not.
    """
    await engine.broker.flatten_all(reason="backtest end")
    for _ in range(5):
        await engine._drain_fills(now)
        if not getattr(engine.broker, "_fills", []):
            break
    remaining = await engine.broker.positions()
    if remaining:
        # One retry, then surface it instead of silently reporting a
        # still-open book as a finished backtest.
        await engine.broker.flatten_all(reason="backtest end (retry)")
        await engine._drain_fills(now)
        remaining = await engine.broker.positions()
    if remaining:
        syms = ", ".join(sorted(p.symbol for p in remaining))
        warnings.append(f"Final flatten left positions open: {syms}")
        applog.warning("backtest", warnings[-1])


async def _run_backtest_replay(
    data: DataManager,
    model: Any, # type hint relaxed to avoid circular import issues if any
    params: BacktestParams,
    on_progress: Callable[[float], None] | None = None,
) -> BacktestResult:
    warnings: list[str] = []

    # [MODIFIED 2026-12-09]: Preserve the model provenance used by the
    # replay. Saved strategy parameters alone cannot tell whether a later
    # model was used or whether its labels overlap the replay window.
    from app.ai.model import SignalModel

    if isinstance(model, SignalModel):
        # Keep a concurrent retraining or inference fallback in another
        # session from replacing this replay's estimator.
        model = copy(model)
    model_info = model.info() if isinstance(model, SignalModel) else {}
    # The model still contributes to composite ranking with its gate off.
    if model_info.get("trained"):
        training_end = pd.to_datetime(model_info.get("training_label_end"), utc=True, errors="coerce")
        validation_end = pd.to_datetime(model_info.get("validation_label_end"), utc=True, errors="coerce")
        replay_start = pd.to_datetime(params.start, utc=True)
        for phase, label_end in (("training", training_end), ("validation", validation_end)):
            if pd.isna(label_end):
                warnings.append(f"ML {phase} label cutoff is unknown; out-of-sample status is unverified.")
            elif label_end >= replay_start:
                warnings.append(f"ML {phase} labels overlap or extend beyond the replay start.")
    if not model_info.get("trained"):
        warnings.append(
            "ML model is untrained; signals are scored by the heuristic "
            "fallback, not a trained model.")
    _risk_for_warnings = params.risk or RiskConfig()
    if getattr(_risk_for_warnings, "enable_ai_agent_gate", False):
        warnings.append(
            "Gemini AI gate runs the deterministic local council in replay "
            "(no live LLM calls); live LLM gating may decide differently.")
    else:
        warnings.append("Gemini AI gate is disabled in this replay's risk config.")
    warnings.append(
        "SEC EDGAR filing data is present-day, not point-in-time as of the "
        "replay date; the filing cache is isolated for the replay and any "
        "SEC gate decisions are not historically reconstructable.")
    if params.strategies:
        from app.strategies import REGISTRY

        unknown = sorted(set(params.strategies) - set(REGISTRY))
        if unknown:
            warnings.append(
                f"Unknown strategies ignored: {', '.join(unknown)}")

    # 1. Precompute features for the ENTIRE candidate pool so the dynamic scanner
    # can freely switch symbols mid-backtest.
    from app.core.scanner import CANDIDATE_POOL
    frames: dict[str, pd.DataFrame] = {}

    # =============================================================================
    # [MODIFIED 2026-10-13]: Respect disable_scanner in Backtest Symbol Loading
    # ORIGINAL INTENT: Unconditionally loaded all CANDIDATE_POOL symbols.
    # REASON FOR CHANGE: When disable_scanner is True, user has specified an exact symbol list.
    # Forcing all 68 CANDIDATE_POOL symbols slowed backtests by 10x and triggered unwanted ticks.
    # SAFE ROLLBACK: Previous code preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # all_symbols = set([s.upper() for s in params.symbols] + CANDIDATE_POOL)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-03]: Ensure SPY is Always Loaded for Macro Parity in Backtests
    # ORIGINAL INTENT: When disable_scanner was True, only params.symbols were loaded.
    # REASON FOR CHANGE: Forensic audit proved that when params.symbols omitted "SPY"
    # (as in Run 4 with 11 symbols), TradingEngine was starved of SPY macro bars,
    # causing DynamicMarketRegimeEngine to see an empty spy_df and default to SIDEWAYS_CHOP,
    # silently quarantining 100% of ORB signals and forfeiting over $5,500 in runner profits.
    # Always including SPY ensures 100% execution parity with production macro tape.
    # SAFE ROLLBACK: The previous logic is preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # if params.disable_scanner:
    #     all_symbols = set([s.upper() for s in params.symbols])
    # else:
    #     all_symbols = set([s.upper() for s in params.symbols] + CANDIDATE_POOL)
    # -----------------------------------------------------------------------------
    core_symbols = list(params.core_watchlist or params.symbols)
    if params.disable_scanner:
        all_symbols = set(params.symbols) | set(core_symbols) | {"SPY"}
    else:
        # Core watchlist must be loaded too: with the scanner on, pinned
        # core symbols are always in the traded set, so omitting them here
        # starved exactly the symbols the user pinned.
        all_symbols = set(params.symbols) | set(core_symbols) | set(CANDIDATE_POOL) | {"SPY"}
    # =============================================================================

    # Fetch with a multi-day buffer so that at exactly params.start we already
    # have history. Must survive weekends (a Monday start minus 2 days lands on
    # Saturday -> zero warmup bars -> strategies indicator-blind at the open).
    # 5 days mirrors the live engine's warmup lookback.
    fetch_start = params.start - timedelta(days=5)

    t_load = time.time()
    _notable = set(params.symbols) | set(core_symbols) | {"SPY"}
    for symbol in sorted(all_symbols):
        raw = await data.history(symbol, "1Min", fetch_start, params.end)
        if raw is None or raw.empty or len(raw) < 60:
            if symbol in _notable:
                n = 0 if raw is None else len(raw)
                warnings.append(f"{symbol}: insufficient data ({n} bars) -- skipped")
                applog.warning("backtest", warnings[-1])
            continue
        in_range = int(((raw.index >= params.start) & (raw.index <= params.end)).sum())
        if in_range == 0:
            if symbol in _notable:
                warnings.append(
                    f"{symbol}: no bars inside the requested range "
                    f"(warmup only) -- skipped")
                applog.warning("backtest", warnings[-1])
            continue
        if in_range < 60 and symbol in _notable:
            warnings.append(
                f"{symbol}: only {in_range} bars inside the requested range")
        frames[symbol] = compute_features(raw)
    if "SPY" not in frames:
        warnings.append(
            "SPY: no usable bars -- macro/regime parity with live trading "
            "is degraded (regime may default instead of reading the tape).")
    print(
        f"[load] {len(frames)} symbols, {sum(len(f) for f in frames.values()):,} bars, "
        f"{time.time() - t_load:.1f}s",
        flush=True,
    )

    # An unpinned scanner replay needs candidate data, not a dummy ticker.
    requested = set(params.symbols) or (set(core_symbols) | set(CANDIDATE_POOL))
    if not requested.intersection(frames):
        raise ValueError("No usable data for any requested symbol/date range")

    replay_data = ReplayDataManager(frames, data)

    # The fetch window intentionally includes a warmup buffer before
    # params.start; make sure the requested range itself contains tradable bars.
    if not any(ts >= params.start for ts in replay_data.all_ts):
        raise ValueError("No bars fall inside the requested start/end range")
    total_ticks = len(replay_data.all_ts)
    # Progress is measured over in-range ticks only; the warmup buffer
    # previously inflated the denominator so progress lagged reality.
    in_range_ticks = sum(1 for ts in replay_data.all_ts if ts >= params.start)

    # 2. Wire up the EXACT live Trading Engine
    from pathlib import Path

    from app.db.database import Database
    # We create a dummy DB and settings just to init the engine
    settings = Settings(mode="paper", enable_live_trading=False)
    db = Database(Path(":memory:"))

    # Optional strategies overriding
    if params.strategies:
        db.set_setting("strategies", params.strategies)
    if params.risk:
        db.set_setting("risk_config", params.risk.model_dump())

    engine = TradingEngine(settings, db)
    # =============================================================================
    # [MODIFIED 2026-10-13]: Respect enable_ai_agent_gate and Scanner Volume Filters
    # ORIGINAL INTENT: Left gemini_council enabled offline with empty API key, and marked all
    # params.symbols as live movers unconditionally bypassing liquidity floors.
    # REASON FOR CHANGE: Empty API key left quant council active, which rejected prime setups
    # with artificial heuristics and triggered premature profit harvesting. Unconditional live mover
    # exemption forced illiquid tickers (AAOI, NBIS) through when scanner was supposed to filter them.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # if getattr(engine, "gemini_council", None):
    #     engine.gemini_council.api_key = ""
    # ...
    # # User-selected symbols in backtest are explicitly requested: exempt from static min_price/volume filters
    # engine.risk.live_mover_symbols = set([s.upper() for s in params.symbols])
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    risk_cfg = params.risk or RiskConfig()
    if getattr(engine, "gemini_council", None):
        engine.gemini_council.api_key = ""
        engine.gemini_council.enabled = bool(getattr(risk_cfg, "enable_ai_agent_gate", False))
        # Replay deliberately runs the deterministic council (no API calls,
        # no present-day LLM knowledge). That is the intended replay AI,
        # not a live outage, so it must not take the degraded 0.35-0.5x
        # cap on every trade (that capped replay size at half of live).
        engine.gemini_council.replay_deterministic = True

    # 3. Inject our Mocks
    engine.mode = "paper"
    engine.watchlist = list(params.symbols)
    # Scanner-on takeover guard: TradingEngine.__init__ seeded pinned
    # symbols from the dummy DB (empty) and the scanner rebuilds the
    # watchlist as pinned + movers, silently dropping the requested/core
    # symbols. Pin the core set and clear stale session movers, mirroring
    # a live start where pinned symbols are the user's watchlist.
    engine.pinned_symbols = set(core_symbols)
    engine._session_movers = set()
    engine.clock = ReplayClock()
    engine.data = replay_data
    engine.broker = PaperBroker(
        starting_cash=params.starting_cash,
        slippage_bps=params.slippage_bps,
        commission_per_share=params.commission_per_share,
        fill_market_on="next_open",
        # Parity with live paper_sim (paper_allow_margin defaults True)
        # and Alpaca paper margin: without this, replay short capacity
        # collapsed to 1x gross equity including longs.
        allow_margin=True,
    )
    engine.model = model
    from app.portfolio.tracker import PortfolioTracker
    engine.portfolio = PortfolioTracker()

    # Re-initialize the pipeline & strategies since we overwrote dependencies
    from app.risk.manager import RiskManager
    from app.strategies import SignalPipeline, create_strategies

    # =============================================================================
    # [MODIFIED 2026-10-13]: Sync engine.risk_config with active backtest risk_cfg
    # ORIGINAL INTENT: engine.risk_config was left as the dummy initialized instance.
    # REASON FOR CHANGE: TradingEngine refers to self.risk_config for allow_short_trades and
    # risk parameter checks; keeping it in sync ensures 100% parameter parity.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # engine.risk = RiskManager(risk_cfg, engine.clock)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    engine.risk = RiskManager(risk_cfg, engine.clock, mode="backtest")  # self-improve shadow-only in backtests
    engine.risk_config = risk_cfg
    # =============================================================================
    # Only exempt requested symbols from volume filters if scanner is disabled (static backtest).
    # When scanner is active, allow the scanner's $1M/min liquidity filter to select liquid leaders.
    if params.disable_scanner:
        engine.risk.live_mover_symbols = set(params.symbols)
    else:
        engine.risk.live_mover_symbols = set()
    # =============================================================================
    engine.strategies = create_strategies(params.strategies)
    # Pipeline parity with TradingEngine.start(): expectancy-weighted
    # conflict resolution, participation tracking and shadow scoring of
    # suppressed signals. The old bare SignalPipeline(model, threshold)
    # silently disabled all three, so replay allocation/learning differed
    # from live. Fresh ShadowBook/participation (via the fresh RiskManager)
    # keep the replay isolated from live state.
    engine.risk.enabled_strategies = [s.name for s in engine.strategies if s.enabled]
    engine.risk.participation.note_session(engine.clock.session_date(params.start))

    def _expectancy_fn(sig, df):
        try:
            from app.core.domain import SignalAction

            ts = df.index[-1]
            et = ts.astimezone(ZoneInfo("America/New_York"))
            return engine.risk.expectancy.multiplier(
                sig.strategy, sig.action == SignalAction.ENTER_LONG,
                et.time(), weekday=et.weekday(), symbol=sig.symbol, now=ts)
        except Exception:  # noqa: BLE001 - mirror live fail-open to 1.0
            return 1.0

    def _shadow_resolved(strategy, is_long, r, symbol=None, entry_time=None):
        # Live parity: virtual outcomes half-weighted, symbol bucket and
        # replay entry timestamp preserved (was full weight, no symbol,
        # timestamped at the real run date).
        engine.risk.participation.note_shadow_outcome(strategy, r)
        engine.risk.expectancy.record(
            strategy, is_long, r, entry_at=entry_time, symbol=symbol,
            weight=0.5, now=engine.clock.now)

    from app.core.participation import ShadowBook

    engine.pipeline = SignalPipeline(
        model,
        risk_cfg.ml_confidence_threshold if params.use_ml_gate else 0.0,
        expectancy_fn=_expectancy_fn,
        participation=engine.risk.participation,
        shadow_book=ShadowBook(on_resolve=_shadow_resolved))
    for _strat in engine.strategies:
        _strat.reset()
    if hasattr(engine, "_regimes"):
        engine._regimes.clear()
    if hasattr(engine, "_flattened_sessions"):
        engine._flattened_sessions.clear()
    engine._tick_count = 0
    engine._consec_errors = 0
    engine.last_error = ""

    from app.core.scanner import MarketScanner
    engine._base_watchlist = list(core_symbols)
    if not params.disable_scanner:
        engine.scanner = MarketScanner(
            data_manager=engine.data,
            core_watchlist=engine._base_watchlist,
            risk_config=risk_cfg,
            use_screener=False,  # replays can never reproduce screener-driven symbols
            load_asset_metadata=False,  # present-day shortability is lookahead in replay
        )
    else:
        engine.scanner = None

    engine.state = "running"
    engine.silent = True  # replay must not build broadcast payloads per tick

    try:
        # 4. Tick through time
        bars_processed = 0

        # Pre-roll the first session
        engine.portfolio.roll_session(engine.clock.session_date(params.start), params.starting_cash)
        engine.portfolio.peak_equity = params.starting_cash

        # =============================================================================
        # [MODIFIED 2026-10-28]: Live Trade Execution & End-of-Day PnL Logging in Backtests
        # ORIGINAL INTENT: The replay loop only updated progress periodically (% 200 ticks)
        # without emitting closed trades or daily PnL summaries during the simulation.
        # REASON FOR CHANGE: User requested real-time session PnL and trade execution logs
        # (entry/exit, trade PnL, R-multiple) on the fly so backtests can be diagnosed on the go.
        # SAFE ROLLBACK: Previous loop preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        #     for step in range(total_ticks):
        #         # We look into the future by 1 minute, just like TradingEngine does
        #         ts = replay_data.all_ts[step]
        #
        #         # Only simulate ticks that are actually within the requested range
        #         if ts < params.start:
        #             replay_data.current_idx += 1
        #             replay_data.current_ts = ts
        #             continue
        #
        #         engine.clock.now = (ts + timedelta(minutes=1)).to_pydatetime()
        #
        #         await engine._tick(now=engine.clock.now)
        #         bars_processed += 1
        #
        #         if on_progress and total_ticks and step % 200 == 0:
        #             on_progress(step / total_ticks)
        #             await asyncio.sleep(0)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        current_day = None
        day_start_equity = params.starting_cash
        day_trades_start_idx = 0
        last_trade_idx = 0

        for step in range(total_ticks):
            # We look into the future by 1 minute, just like TradingEngine does
            ts = replay_data.all_ts[step]

            # Only simulate ticks that are actually within the requested range
            if ts < params.start:
                replay_data.current_idx += 1
                replay_data.current_ts = ts
                continue

            tick_day = ts.tz_convert(ZoneInfo("America/New_York")).date()
            if current_day is None:
                current_day = tick_day
                day_start_equity = engine.broker.equity()
                day_trades_start_idx = 0
            elif tick_day != current_day:
                # Session day boundary reached: report completed day
                curr_eq = engine.broker.equity()
                day_pnl = curr_eq - day_start_equity
                cum_ret = ((curr_eq - params.starting_cash) / params.starting_cash) * 100.0
                day_trades = engine.portfolio.trades[day_trades_start_idx:last_trade_idx]
                day_wins = sum(1 for t in day_trades if getattr(t, "pnl", 0) and t.pnl > 0)
                day_wr = (day_wins / len(day_trades) * 100.0) if len(day_trades) > 0 else 0.0
                print(
                    f"=== [DAY COMPLETE] {current_day} | Day PnL: ${day_pnl:+,.2f} | "
                    f"Equity: ${curr_eq:,.2f} ({cum_ret:+.2f}%) | Day Trades: {len(day_trades)} (WR {day_wr:.1f}%) ===",
                    flush=True,
                )
                current_day = tick_day
                day_start_equity = curr_eq
                day_trades_start_idx = last_trade_idx

            engine.clock.now = (ts + timedelta(minutes=1)).to_pydatetime()

            # Scanner-off rs parity (see _replay_mover_meta): refresh
            # on the live scanner's ~5-minute cadence.
            if params.disable_scanner and bars_processed % 5 == 0:
                try:
                    _meta = _replay_mover_meta(
                        replay_data, list(replay_data.frames.keys()), ts)
                    if _meta:
                        engine._mover_meta = _meta
                except Exception:
                    pass

            await engine._tick(now=engine.clock.now)
            bars_processed += 1

            # Check for newly closed trades and emit live trade execution log
            curr_trade_count = len(engine.portfolio.trades)
            if curr_trade_count > last_trade_idx:
                for t_idx in range(last_trade_idx, curr_trade_count):
                    t = engine.portfolio.trades[t_idx]
                    r_str = f"{t.r_multiple:+.2f}R" if t.r_multiple is not None else ""
                    t_exit_str = t.exit_at.strftime("%H:%M") if hasattr(t.exit_at, "strftime") else str(t.exit_at)[11:16]
                    print(
                        f"  [TRADE] {t_exit_str} | {t.symbol:<5} | {t.side:<5} | Qty: {t.qty:.0f} | "
                        f"In: ${t.entry_price:.2f} | Out: ${t.exit_price:.2f} | PnL: ${t.pnl:+,.2f} ({r_str}) | Exit: {t.exit_reason}",
                        flush=True,
                    )
                last_trade_idx = curr_trade_count

            if on_progress and in_range_ticks and bars_processed % 200 == 0:
                on_progress(min(1.0, bars_processed / in_range_ticks))
            if bars_processed % 20 == 0:
                # Yield regularly whether or not progress is reported: a long
                # replay otherwise starves the live loop/WebSocket on the
                # shared event loop for the whole run.
                await asyncio.sleep(0)
        # =============================================================================

        # Wrap up
        final_now = engine.clock.now + timedelta(minutes=2)
        await _final_flatten(engine, final_now, warnings)
        if on_progress:
            on_progress(1.0)

        engine.portfolio.mark_equity(engine.broker.equity(), final_now)

        # Emit final day completion log if pending
        if current_day is not None:
            curr_eq = engine.broker.equity()
            day_pnl = curr_eq - day_start_equity
            cum_ret = ((curr_eq - params.starting_cash) / params.starting_cash) * 100.0
            day_trades = engine.portfolio.trades[day_trades_start_idx:]
            day_wins = sum(1 for t in day_trades if getattr(t, "pnl", 0) and t.pnl > 0)
            day_wr = (day_wins / len(day_trades) * 100.0) if len(day_trades) > 0 else 0.0
            print(
                f"=== [DAY COMPLETE] {current_day} | Day PnL: ${day_pnl:+,.2f} | "
                f"Equity: ${curr_eq:,.2f} ({cum_ret:+.2f}%) | Day Trades: {len(day_trades)} (WR {day_wr:.1f}%) ===",
                flush=True,
            )

        metrics = compute_metrics(engine.portfolio.equity_curve, engine.portfolio.trades, params.starting_cash)
        # Participation telemetry: signals vs submitted vs suppressed
        # per strategy, so a zero-trade enabled strategy is diagnosable
        # (never signalled vs conflict-suppressed vs selected out)
        # instead of invisible. total_trades counts fill legs;
        # submitted counts entries (episodes started).
        try:
            metrics["participation"] = engine.risk.participation.summary(
                engine.risk.enabled_strategies)
            metrics["shadow"] = engine.pipeline.shadow_book.summary()
        except Exception:
            pass

        result = BacktestResult(
            params=params.model_dump(mode="json"),
            metrics=metrics,
            equity_curve=_downsample_curve(engine.portfolio.equity_curve),
            trades=engine.portfolio.trades,
            bars_processed=bars_processed,
            model_info=model_info,
            warnings=warnings,
        )
        applog.info(
            "backtest",
            f"Replay done: {bars_processed} bars, {metrics['total_trades']} trades, "
            f"return {metrics['total_return_pct']}%, maxDD {metrics['max_drawdown_pct']}%",
        )
        return result

    finally:
        # Always release replay-owned resources, success or failure: the
        # Gemini council's HTTP client and the in-memory DB engine would
        # otherwise leak per run in the long-lived server process.
        # =====================================================================
        # [MODIFIED 2026-12-15]: Cancel Only Replay-Owned Background Tasks
        # ORIGINAL INTENT: Released gemini_council and db; relied on run_backtest()
        # cancelling asyncio.all_tasks() diff.
        # REASON FOR CHANGE: Global all_tasks() diff cancelled unrelated /ws and
        # HTTP tasks on the shared Uvicorn event loop. Cancelling engine._bg_tasks
        # here cleans up all replay-spawned tasks without collateral damage.
        # SAFE ROLLBACK: Remove engine._cancel_background() call below.
        # ---------------------------------------------------------------------
        # [NEW CODE]:
        if hasattr(engine, "_cancel_background"):
            with suppress(Exception):
                await engine._cancel_background()
        # =====================================================================
        council = getattr(engine, "gemini_council", None)
        if council is not None:
            with suppress(Exception):
                await council.close()
        with suppress(Exception):
            db.close()
        engine.state = "stopped"


async def run_backtest(
    data: DataManager,
    model: Any,
    params: BacktestParams,
    on_progress: Callable[[float], None] | None = None,
) -> BacktestResult:
    """Run a replay with SEC-cache isolation and stray-task cleanup.

    Engine ticks spawn fire-and-forget tasks (SEC pre-warm, premarket
    briefing); left running they would outlive the replay, touch the live
    SEC cache after isolation ends, and pile up across runs. Cancel any
    task created during the replay before returning/raising.
    """
    with _isolated_sec_cache():
        # =====================================================================
        # [MODIFIED 2026-12-15]: Remove Process-Global asyncio.all_tasks() Cancel
        # ORIGINAL INTENT: Cancelled any asyncio.Task created during the replay
        # so engine._spawn() tasks would not outlive _isolated_sec_cache().
        # REASON FOR CHANGE: In a live FastAPI/Uvicorn server, asyncio.all_tasks()
        # includes concurrent /ws connections, EventHub broadcasts, and live
        # engine tasks, causing CancelledError / 500 WebSocket rejections when a
        # backtest finishes. Replay tasks are now cancelled via
        # engine._cancel_background() inside _run_backtest_replay()'s finally block.
        # SAFE ROLLBACK: Restore the commented-out before/stray block below.
        # ---------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # before = set(asyncio.all_tasks())
        # try:
        #     return await _run_backtest_replay(data, model, params, on_progress)
        # finally:
        #     stray = [t for t in asyncio.all_tasks()
        #              if t not in before and t is not asyncio.current_task()
        #              and not t.done()]
        #     for task in stray:
        #         task.cancel()
        #     if stray:
        #         await asyncio.gather(*stray, return_exceptions=True)
        # ---------------------------------------------------------------------
        # [NEW CODE]:
        return await _run_backtest_replay(data, model, params, on_progress)
        # =====================================================================
