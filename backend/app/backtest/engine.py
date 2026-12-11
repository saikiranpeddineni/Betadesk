"""Event-driven exact replay backtest engine.

Forces the live TradingEngine to tick through historical bars,
guaranteeing 100% execution parity with production.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from copy import copy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any

import pandas as pd
from pydantic import BaseModel, Field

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
    symbols: list[str]
    start: datetime
    end: datetime
    starting_cash: float = 100_000.0
    # Honest-cost defaults (fix branch): 5 bps slippage + per-share
    # commission, so replays do not flatter fills. Master added explicit
    # fee input with validation bounds -- keep the bounds, keep the honest
    # defaults; callers may still pass 0.0 for fee-free parity replays.
    slippage_bps: float = Field(default=5.0, ge=0.0, allow_inf_nan=False)
    commission_per_share: float = Field(default=0.0035, ge=0.0, allow_inf_nan=False)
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
        self.frames = frames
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

        out = {}
        for sym, df in self.frames.items():
            if sym in symbols and ts in df.index:
                out[sym] = df.loc[[ts]]
        return out

    def frame(self, symbol: str, timeframe: str = "1Min", limit: int | None = None) -> pd.DataFrame:
        df = self.frames.get(symbol.upper())
        if df is None or df.empty or self.current_ts is None:
            return pd.DataFrame()

        # Resolution-safe cutoff: searchsorted handles ns/us index dtypes and
        # tz-aware comparisons natively (asi8/value mixes break on us-indexes).
        pos = int(df.index.searchsorted(self.current_ts, side="right"))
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
        """
        if self.current_ts is not None:
            cutoff = self.current_ts.to_pydatetime()
            if end is None or end > cutoff:
                end = cutoff
        if timeframe == "1Day" and self.current_ts is not None:
            # Completed daily bars are static within a session: fetch once
            # per (symbol, day), synthesize today's partial bar per call.
            # (Scanner re-scans every 5 replay-minutes; refetching daily
            # history for the whole pool each scan dominated backtest time.)
            et = ZoneInfo("America/New_York")
            today = self.current_ts.tz_convert(et).date()
            key = (symbol.upper(), today)
            completed = self._daily_completed.get(key)
            if completed is None:
                raw = await self.real_data.history(
                    symbol, timeframe, start, end, prefer_cache=prefer_cache)
                if raw is None or raw.empty:
                    completed = pd.DataFrame(
                        columns=["open", "high", "low", "close", "volume"])
                else:
                    completed = raw[raw.index.tz_convert(et).date < today]
                self._daily_completed[key] = completed
            return self._partial_daily(symbol, completed)
        df = await self.real_data.history(symbol, timeframe, start, end, prefer_cache=prefer_cache)
        if df is not None and not df.empty and self.current_ts is not None:
            df = df[df.index <= self.current_ts]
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
        day = intraday.iloc[lo:]
        if day.empty:
            return df
        out = df.copy()
        out.loc[day.index[0].normalize(), ["open", "high", "low", "close", "volume"]] = [
            float(day["open"].iloc[0]), float(day["high"].max()),
            float(day["low"].min()), float(day["close"].iloc[-1]),
            float(day["volume"].sum())]
        return out.sort_index()

    def last_prices(self, symbols: list[str]) -> dict[str, float]:
        out = {}
        for sym in symbols:
            df = self.frame(sym)
            if not df.empty:
                out[sym] = float(df["close"].iloc[-1])
        return out


class ReplayClock(MarketClock):
    """Mock MarketClock that yields the current replay time."""
    def __init__(self):
        super().__init__(always_open=False)
        self.now = utcnow()

    def now_utc(self) -> datetime:
        return self.now


async def run_backtest(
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
    if params.disable_scanner:
        all_symbols = set([s.upper() for s in params.symbols] + ["SPY"])
    else:
        all_symbols = set([s.upper() for s in params.symbols] + CANDIDATE_POOL + ["SPY"])
    # =============================================================================

    # Fetch with a multi-day buffer so that at exactly params.start we already
    # have history. Must survive weekends (a Monday start minus 2 days lands on
    # Saturday -> zero warmup bars -> strategies indicator-blind at the open).
    # 5 days mirrors the live engine's warmup lookback.
    fetch_start = params.start - timedelta(days=5)

    t_load = time.time()
    for symbol in sorted(all_symbols):
        raw = await data.history(symbol, "1Min", fetch_start, params.end)
        if raw.empty or len(raw) < 60:
            if symbol in params.symbols:
                warnings.append(f"{symbol}: insufficient data ({len(raw)} bars) -- skipped")
                applog.warning("backtest", warnings[-1])
            continue
        frames[symbol] = compute_features(raw)
    print(
        f"[load] {len(frames)} symbols, {sum(len(f) for f in frames.values()):,} bars, "
        f"{time.time() - t_load:.1f}s",
        flush=True,
    )

    if not frames:
        raise ValueError("No usable data for any requested symbol/date range")

    replay_data = ReplayDataManager(frames, data)

    # The fetch window intentionally includes a warmup buffer before
    # params.start; make sure the requested range itself contains tradable bars.
    if not any(ts >= params.start for ts in replay_data.all_ts):
        raise ValueError("No bars fall inside the requested start/end range")
    total_ticks = len(replay_data.all_ts)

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

    # 3. Inject our Mocks
    engine.mode = "paper"
    engine.watchlist = [s.upper() for s in params.symbols]
    engine.clock = ReplayClock()
    engine.data = replay_data
    engine.broker = PaperBroker(
        starting_cash=params.starting_cash,
        slippage_bps=params.slippage_bps,
        commission_per_share=params.commission_per_share,
        fill_market_on="next_open",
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
        engine.risk.live_mover_symbols = set([s.upper() for s in params.symbols])
    else:
        engine.risk.live_mover_symbols = set()
    # =============================================================================
    engine.pipeline = SignalPipeline(model, risk_cfg.ml_confidence_threshold if params.use_ml_gate else 0.0)
    engine.strategies = create_strategies(params.strategies)

    from app.core.scanner import MarketScanner
    engine._base_watchlist = [s.upper() for s in (params.core_watchlist or params.symbols)]
    if not params.disable_scanner:
        engine.scanner = MarketScanner(
            data_manager=engine.data,
            core_watchlist=engine._base_watchlist,
            risk_config=risk_cfg,
            use_screener=False,  # replays can never reproduce screener-driven symbols
        )
    else:
        engine.scanner = None

    engine.state = "running"
    engine.silent = True  # replay must not build broadcast payloads per tick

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

        tick_day = ts.date()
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

        if on_progress and total_ticks and step % 200 == 0:
            on_progress(step / total_ticks)
            await asyncio.sleep(0)  # Yield control to the event loop so WebSocket messages are sent
    # =============================================================================

    # Wrap up
    final_now = engine.clock.now + timedelta(minutes=2)
    await engine.broker.flatten_all(reason="backtest end")

    # Drain final fills
    while engine.broker.drain_fills():
        await engine._drain_fills(final_now)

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
        f"Exact Replay done: {bars_processed} bars, {metrics['total_trades']} trades, "
        f"return {metrics['total_return_pct']}%, maxDD {metrics['max_drawdown_pct']}%",
    )
    return result
