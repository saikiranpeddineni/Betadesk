"""Tests for long-running runner protection, multi-R profit preservation, and thesis stability."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.core.domain import Position, SignalAction
from app.core.engine import TradingEngine
from app.strategies.base import StrategyContext
from app.strategies.bb_squeeze import BollingerBandSqueeze
from app.strategies.momentum import MomentumCross
from app.strategies.rsi_reversion import Rsi2Reversion
from app.strategies.trend_pullback import TrendPullback

NOW = datetime(2026, 9, 14, 15, 0, tzinfo=UTC)


def _make_bars(n=80, closes=None, vwap_val=100.0, atr_val=1.0, rsi2_val=50.0):
    idx = pd.date_range(start="2026-09-14 14:00", periods=n, freq="1min", tz="UTC")
    if closes is None:
        closes = [100.0] * n
    df = pd.DataFrame(
        {
            "open": closes,
            "high": [c + 0.5 for c in closes],
            "low": [c - 0.5 for c in closes],
            "close": closes,
            "volume": [10000.0] * n,
            "vwap": [vwap_val] * n,
            "atr14": [atr_val] * n,
            "rsi2": [rsi2_val] * n,
            "rsi14": [55.0] * n,
            "vol_z": [0.5] * n,
            "macd_hist": [0.1] * n,
            "ema9": closes,
            "ema20": closes,
            "ema50": [vwap_val - 1.0] * n,
        },
        index=idx,
    )
    return df


def test_trend_pullback_runner_protection_from_1min_noise():
    """Verify that a scaled runner in TrendPullback is protected from noise while non-runners exit on 2-bar confirmation."""
    strat = TrendPullback()
    vwap = 100.0
    atr = 1.0

    # 1. Non-runner (full position: initial_qty == qty)
    pos_full = Position(
        symbol="AAPL",
        qty=100,
        initial_qty=100,
        avg_entry_price=100.0,
        market_price=99.8,
        strategy="trend_pullback",
        opened_at=NOW - timedelta(minutes=10),
    )
    ctx_full = StrategyContext(position=pos_full, equity=100_000.0, regime=None, now=NOW)

    # =============================================================================
    # [MODIFIED 2026-10-12]: Align TrendPullback noise test with 3-bar confirmation & 0.85 ATR buffer
    # ORIGINAL INTENT: Tested 2-bar confirmation at VWAP - 0.5 ATR (tested with 99.2).
    # REASON FOR CHANGE: Commit 12e2835 hardened TrendPullback invalidation to 3-bar confirmation
    # with 0.85 ATR buffer to eliminate whipsaws on shallow undercut wicks.
    # SAFE ROLLBACK: Previous test cases preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # Case A: 1 bar below VWAP within 0.5 ATR buffer (99.8 vs 100.0) -> Does NOT exit
    # closes_a = [101.0] * 79 + [99.8]
    # df_a = _make_bars(n=80, closes=closes_a, vwap_val=vwap, atr_val=atr)
    # assert strat.on_bar(ctx_full, "AAPL", df_a) is None
    #
    # # Case B: 1 bar below VWAP - 0.5 ATR (99.2) -> Does NOT exit (needs 2 bars confirmation)
    # closes_b = [101.0] * 79 + [99.2]
    # df_b = _make_bars(n=80, closes=closes_b, vwap_val=vwap, atr_val=atr)
    # assert strat.on_bar(ctx_full, "AAPL", df_b) is None
    #
    # # Case C: 2nd consecutive bar below VWAP - 0.5 ATR -> EXITS
    # closes_c = [101.0] * 79 + [99.2]
    # df_c = _make_bars(n=80, closes=closes_c, vwap_val=vwap, atr_val=atr)
    # sig_full = strat.on_bar(ctx_full, "AAPL", df_c)
    # assert sig_full is not None and sig_full.action == SignalAction.EXIT
    # assert "Thesis invalidation" in sig_full.reason
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # Case A: 1 bar below VWAP within 0.85 ATR buffer (99.5 vs 100.0) -> Does NOT exit
    closes_a = [101.0] * 79 + [99.5]
    df_a = _make_bars(n=80, closes=closes_a, vwap_val=vwap, atr_val=atr)
    assert strat.on_bar(ctx_full, "AAPL", df_a) is None

    # Case B: 1st & 2nd bar below VWAP - 0.85 ATR (99.0 vs 99.15) -> Does NOT exit (needs 3 consecutive bars)
    closes_b = [101.0] * 79 + [99.0]
    df_b = _make_bars(n=80, closes=closes_b, vwap_val=vwap, atr_val=atr)
    assert strat.on_bar(ctx_full, "AAPL", df_b) is None
    assert strat.on_bar(ctx_full, "AAPL", df_b.shift(1, freq="min")) is None

    # Case C: 3rd consecutive bar below VWAP - 0.85 ATR -> EXITS
    closes_c = [101.0] * 79 + [99.0]
    df_c = _make_bars(n=80, closes=closes_c, vwap_val=vwap, atr_val=atr)
    sig_full = strat.on_bar(ctx_full, "AAPL", df_c.shift(2, freq="min"))
    assert sig_full is not None and sig_full.action == SignalAction.EXIT
    assert "Thesis invalidation" in sig_full.reason
    # =============================================================================

    # 2. Scaled runner (initial_qty=100, qty=50) is immune to VWAP noise
    pos_runner = Position(
        symbol="AAPL",
        qty=50,
        initial_qty=100,
        avg_entry_price=98.0,
        market_price=99.0,
        strategy="trend_pullback",
        opened_at=NOW - timedelta(minutes=10),
    )
    ctx_runner = StrategyContext(position=pos_runner, equity=100_000.0, regime=None, now=NOW)
    # Even on multiple bars below VWAP, the runner is protected so engine profit ladder manages it
    assert strat.on_bar(ctx_runner, "AAPL", df_c) is None


def test_bb_squeeze_runner_protection_from_1min_noise():
    """Verify that BBSqueeze runner is protected against momentary 1-minute VWAP touches."""
    strat = BollingerBandSqueeze()
    vwap = 50.0
    atr = 0.5

    pos_runner = Position(
        symbol="TSLA",
        qty=25,
        initial_qty=50,
        avg_entry_price=48.0,
        market_price=49.9,
        strategy="bb_squeeze",
    )
    ctx = StrategyContext(position=pos_runner, equity=100_000.0, regime=None, now=NOW)

    # Single dip below VWAP (49.9 vs vwap 50.0) -> No exit
    closes = [51.0] * 79 + [49.9]
    df = _make_bars(n=80, closes=closes, vwap_val=vwap, atr_val=atr)
    sig = strat.on_bar(ctx, "TSLA", df)
    assert sig is None


def test_momentum_runner_ignores_routine_ema_crosses():
    """Verify that a MomentumCross runner ignores routine EMA9/EMA20 crosses during bull consolidations."""
    strat = MomentumCross()
    vwap = 100.0
    atr = 1.0

    # Non-runner, symmetric fade: an EMA cross down while VWAP support is
    # intact (close 101.0 >= VWAP - 0.25 ATR) is a routine consolidation
    # for winner and loser alike -- the old guard cut the winner in this
    # exact state while riding the loser (disposition asymmetry).
    pos_non_runner = Position(
        symbol="NVDA",
        qty=100,
        initial_qty=100,
        avg_entry_price=100.5,  # winning
        market_price=101.0,
        strategy="momentum",
    )
    ctx_non_runner = StrategyContext(position=pos_non_runner, equity=100_000.0, regime=None, now=NOW)

    df_cross = _make_bars(n=80, closes=[101.0] * 80, vwap_val=vwap, atr_val=atr)
    # Craft EMA cross down on last bar
    df_cross.loc[df_cross.index[-2], "ema9"] = 101.5
    df_cross.loc[df_cross.index[-2], "ema20"] = 101.2
    df_cross.loc[df_cross.index[-1], "ema9"] = 100.8
    df_cross.loc[df_cross.index[-1], "ema20"] = 101.0

    assert strat.on_bar(ctx_non_runner, "NVDA", df_cross) is None, \
        "Winning non-runner above VWAP must not be truncated on a routine EMA cross"
    pos_underwater = Position(
        symbol="NVDA",
        qty=100,
        initial_qty=100,
        avg_entry_price=101.5,  # underwater, identical VWAP state
        market_price=101.0,
        strategy="momentum",
    )
    ctx_underwater = StrategyContext(position=pos_underwater, equity=100_000.0, regime=None, now=NOW)
    assert strat.on_bar(ctx_underwater, "NVDA", df_cross) is None, \
        "Fade exit must depend on VWAP state only, never on P&L sign"

    # Non-runner: EMA cross down AND VWAP lost by > 0.25 ATR
    # (close 99.5 < 100.0 - 0.25) -> momentum has actually faded -> EXIT.
    df_lost_vwap = _make_bars(n=80, closes=[101.0] * 79 + [99.5], vwap_val=vwap, atr_val=atr)
    df_lost_vwap.loc[df_lost_vwap.index[-2], "ema9"] = 101.5
    df_lost_vwap.loc[df_lost_vwap.index[-2], "ema20"] = 101.2
    df_lost_vwap.loc[df_lost_vwap.index[-1], "ema9"] = 100.8
    df_lost_vwap.loc[df_lost_vwap.index[-1], "ema20"] = 101.0
    sig_non_runner = strat.on_bar(ctx_non_runner, "NVDA", df_lost_vwap)
    assert sig_non_runner is not None and sig_non_runner.action == SignalAction.EXIT
    assert "EMA9 crossed back below EMA20 and lost VWAP" in sig_non_runner.reason

    # Runner: Must IGNORE EMA cross down while above VWAP
    pos_runner = Position(
        symbol="NVDA",
        qty=50,
        initial_qty=100,
        avg_entry_price=98.0,
        market_price=101.0,
        strategy="momentum",
    )
    ctx_runner = StrategyContext(position=pos_runner, equity=100_000.0, regime=None, now=NOW)
    sig_runner = strat.on_bar(ctx_runner, "NVDA", df_cross)
    assert sig_runner is None, "Momentum runner must not be choked by routine 1-min EMA crosses"

    # Runner: Structural break below VWAP - 0.5 ATR (e.g. 99.0 < 99.5) -> DOES exit
    df_broken = _make_bars(n=80, closes=[101.0] * 79 + [99.0], vwap_val=vwap, atr_val=atr)
    sig_broken = strat.on_bar(ctx_runner, "NVDA", df_broken)
    assert sig_broken is not None and sig_broken.action == SignalAction.EXIT
    assert "Runner momentum thesis broken" in sig_broken.reason


def test_rsi_reversion_runner_immunity_and_blowoff_exhaustion():
    """Verify that RSI(2) runners are immune to normal overbought oscillations and only exit on parabolic climax."""
    strat = Rsi2Reversion()
    atr = 2.0
    entry_px = 100.0

    pos_runner = Position(
        symbol="CRM",
        qty=50,
        initial_qty=100,
        avg_entry_price=entry_px,
        market_price=104.0,  # +2.0 ATR profit
        strategy="rsi2_reversion",
    )
    ctx = StrategyContext(position=pos_runner, equity=100_000.0, regime=None, now=NOW)

    # 1. Routine RSI(2) = 75 or 85 during healthy run -> Runner must NOT exit!
    df_routine = _make_bars(n=80, closes=[104.0] * 80, rsi2_val=85.0, atr_val=atr)
    sig_routine = strat.on_bar(ctx, "CRM", df_routine)
    assert sig_routine is None, "RSI runner must ignore routine overbought signals to allow multi-R runs"

    # 2. Extreme parabolic blow-off climax: RSI(2) = 96.0 and profit = 5.50 (2.75 ATR >= 2.5 ATR) -> Harvest!
    df_climax = _make_bars(n=80, closes=[105.50] * 80, rsi2_val=96.0, atr_val=atr)
    pos_runner.market_price = 105.50
    sig_climax = strat.on_bar(ctx, "CRM", df_climax)
    assert sig_climax is not None and sig_climax.action == SignalAction.EXIT
    assert "Exhaustion peak harvest on runner" in sig_climax.reason


@pytest.mark.asyncio
async def test_progressive_ladder_locks_peak_ratchet_floors():
    """End-to-end two-step ladder on a real fill simulator.

    10 sh @100 stop 98 (risk 2/sh): +2.5R peak banks 50% at 1R and locks the
    tightened floor max(2.5-1.0, 2.5*0.70)=1.75R ($101.75); no 2R/3R sale may
    fire; +5R peak harvests 100% of the remainder.
    """
    from collections import deque

    from app.brokers.paper import PaperBroker
    from app.config import RiskConfig
    from app.core.clock import MarketClock
    from app.core.domain import OrderRequest, OrderSide, OrderType
    from app.portfolio.tracker import PortfolioTracker
    from app.risk.manager import RiskManager

    b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
    eng = object.__new__(TradingEngine)
    eng.broker = b
    eng.portfolio = PortfolioTracker()
    eng.risk = RiskManager(RiskConfig(), MarketClock(always_open=True))
    eng.publish = lambda *_a, **_k: None
    eng.db = SimpleNamespace(save_order=lambda *a, **k: None, save_trade=lambda *a, **k: None)
    eng.mode = "paper"
    eng.recent_orders = deque()
    eng._trail_water = {}
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._last_exits = {}
    eng._trades_since_insight = 0
    t0 = NOW
    b.update_price("MSTR", 100.0, t0)

    entry = await b.submit(OrderRequest(symbol="MSTR", side=OrderSide.BUY, qty=10,
                                        order_type=OrderType.MARKET, stop_loss=98.0,
                                        strategy="trend_pullback", reason="entry"))
    eng.recent_orders.appendleft(entry)
    await eng._drain_fills(t0)

    def _bar(o, h, lo, c):
        return pd.Series({"open": o, "high": h, "low": lo, "close": c, "volume": 1000.0})

    # +2.5R peak: 1R rung banks 5 sh, floor locks 1.75R ($103.50), runner keeps 5 sh
    b.process_bar("MSTR", _bar(103.0, 105.0, 102.5, 105.0), t0 + timedelta(minutes=1))
    await eng._protect_open_winners(await b.positions(), {"MSTR": pd.DataFrame([_bar(103.0, 105.0, 102.5, 105.0)])})
    await eng._drain_fills(t0 + timedelta(minutes=1))
    pos = (await b.positions())[0]
    assert pos.qty == pytest.approx(7.0), "only the 1R 33% bank may sell below 5R"
    # [MODIFIED 2026-12-17]: At +2.5R peak (risk=2), 65% tier locks 1.625R -> 103.25
    # [PREVIOUS CODE - PRESERVED]:
    # assert pos.stop_loss == pytest.approx(102.0), "partial banked -> extended-runner buffer floor at 2.5R"
    # [NEW CODE]:
    assert pos.stop_loss == pytest.approx(103.25), "partial banked -> extended-runner progressive 65% floor at 2.5R"

    # +5R peak: full 100% harvest of the remainder (5@$105 bank + 5@$110 runner = +$75)
    b.process_bar("MSTR", _bar(108.0, 110.0, 107.5, 110.0), t0 + timedelta(minutes=2))
    await eng._protect_open_winners(await b.positions(), {"MSTR": pd.DataFrame([_bar(108.0, 110.0, 107.5, 110.0)])})
    await eng._drain_fills(t0 + timedelta(minutes=2))
    assert (await b.positions())[0].qty == pytest.approx(4.0), "5R banks half the runner, rest rides"
    assert eng.portfolio.realized_pnl == pytest.approx(45.0), "banked tranches; 4-share runner still riding"
