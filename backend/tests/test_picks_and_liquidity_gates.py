"""Tests for liquidity gates, volume participation caps, and noise-proof stop cushions on live picks."""

from datetime import UTC, datetime
import numpy as np
import pandas as pd
import pytest

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Signal, SignalAction
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.rsi_reversion import Rsi2Reversion

NOW = datetime(2026, 9, 15, 15, 0, tzinfo=UTC)


# =============================================================================
# [MODIFIED 2026-11-11]: Dynamically Default vwap to base_px in _make_bars
# ORIGINAL INTENT: vwap defaulted to static 100.0.
# REASON FOR CHANGE: When base_px is 10.0 or 50.0, static vwap=100.0 triggered
# 'opening noise veto: long price below VWAP (10.00 < 100.00)' before reaching
# liquidity floor and volume participation cap assertions.
# SAFE ROLLBACK: Preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# # =============================================================================
# [MODIFIED 2026-11-11]: Dynamically default vwap to base_px in _make_bars
# ORIGINAL INTENT: Hardcoded vwap=100.0, causing sub-$100 stocks ($10 ASST, $50 CRWD)
# to fail opening noise VWAP check when tests run between 09:30 and 09:45 ET.
# REASON FOR CHANGE: Ensure VWAP tracks base_px by default so test bars reflect realistic pricing.
# SAFE ROLLBACK: Preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def _make_bars(n=40, base_px=100.0, volume=10_000.0, atr=1.0, vwap=100.0):
# -----------------------------------------------------------------------------
# [NEW CODE]:
def _make_bars(n=40, base_px=100.0, volume=10_000.0, atr=1.0, vwap=None):
    if vwap is None:
        vwap = base_px
# =============================================================================
#     idx = pd.date_range(start="2026-09-15 14:00", periods=n, freq="1min", tz="UTC")
#     df = pd.DataFrame(
#         {
#             "open": [base_px] * n,
#             "high": [base_px + 0.5] * n,
#             "low": [base_px - 0.5] * n,
#             "close": [base_px] * n,
#             "volume": [volume] * n,
#             "vwap": [vwap] * n,
#             "atr14": [atr] * n,
#             "rsi2": [4.0] * n,
#             "ema20": [base_px + 0.1] * n,
#             "ema50": [base_px - 0.2] * n,
#         },
#         index=idx,
#     )
#     return df
# -----------------------------------------------------------------------------
# [NEW CODE]:
def _make_bars(n=40, base_px=100.0, volume=10_000.0, atr=1.0, vwap=None):
    vwap_val = base_px if vwap is None else vwap
    idx = pd.date_range(start="2026-09-15 14:00", periods=n, freq="1min", tz="UTC")
    df = pd.DataFrame(
        {
            "open": [base_px] * n,
            "high": [base_px + 0.5] * n,
            "low": [base_px - 0.5] * n,
            "close": [base_px] * n,
            "volume": [volume] * n,
            "vwap": [vwap_val] * n,
            "atr14": [atr] * n,
            "rsi2": [4.0] * n,
            "ema20": [base_px + 0.1] * n,
            "ema50": [base_px - 0.2] * n,
        },
        index=idx,
    )
    return df
# =============================================================================


def test_live_mover_illiquid_volume_rejected():
    """Live movers use a relaxed $5k/min floor: truly dead tape is still rejected,
    but NVAX-style early movers (~$7.8k/min on 2026-10-05) are no longer blocked."""
    cfg = RiskConfig()
    rm = RiskManager(cfg, MarketClock(always_open=True))
    rm.live_mover_symbols.add("ASST")

    ctx = AccountContext(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
    )

    sig = Signal(
        symbol="ASST",
        action=SignalAction.ENTER_LONG,
        price=10.00,
        stop_loss=9.50,
        confidence=0.8,
        strategy="rsi2_reversion",
    )

    # 1. Illiquid mover: 200 shares/min * $10 = $2,000/min (< $5k mover floor) -> REJECTED
    bars_illiquid = _make_bars(n=40, base_px=10.0, volume=200.0)
    dec_illiquid = rm.evaluate_entry(sig, ctx, bars_illiquid)
    assert dec_illiquid.approved is False
    assert "illiquid" in dec_illiquid.reason

    # 2. Early mover $7,000/min < IEX-scaled floor $7,500 -> REJECTED
    bars_early_mover = _make_bars(n=40, base_px=10.0, volume=700.0)
    assert rm.evaluate_entry(sig, ctx, bars_early_mover).approved is False

    # 3. Liquid mover: 3,000 shares/min * $10 = $30,000/min -> APPROVED
    bars_liquid = _make_bars(n=40, base_px=10.0, volume=3000.0)
    dec_liquid = rm.evaluate_entry(sig, ctx, bars_liquid)
    assert dec_liquid.approved is True


def test_non_mover_keeps_standard_liquidity_floor():
    """Non-movers (no screener tag, quiet volume) still need the full $15k/min floor."""
    rm = RiskManager(RiskConfig(), MarketClock(always_open=True))
    ctx = AccountContext(
        equity=100_000.0, cash=50_000.0, buying_power=100_000.0, positions=[],
        day_pnl=0.0, session_start_equity=100_000.0, peak_equity=100_000.0, day_trades_today=0,
    )
    sig = Signal(symbol="QUIET", action=SignalAction.ENTER_LONG, price=10.00, stop_loss=9.50,
                 confidence=0.8, strategy="rsi2_reversion")
    dec = rm.evaluate_entry(sig, ctx, _make_bars(n=40, base_px=10.0, volume=700.0))
    assert dec.approved is False
    assert "illiquid" in dec.reason


def test_volume_participation_cap():
    """Verify that order qty is capped to at most 50% of the median 1-minute volume."""
    cfg = RiskConfig(
        risk_per_trade_pct=0.35,  # $350 on $100k
        max_order_shares=1500,
        max_volume_participation_pct=50.0,
    )
    rm = RiskManager(cfg, MarketClock(always_open=True))

    ctx = AccountContext(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
    )

    # Stock at $50.00 with 0.50 stop distance (planned risk = $350 / 0.50 = 700 shares)
    sig = Signal(
        symbol="CRWD",
        action=SignalAction.ENTER_LONG,
        price=50.00,
        stop_loss=49.50,
        confidence=0.8,
        strategy="trend_pullback",
    )
    # Median 1-min volume is 600 shares (50% = 300 shares)
    bars = _make_bars(n=40, base_px=50.0, volume=600.0)
    decision = rm.evaluate_entry(sig, ctx, bars)
    assert decision.approved is True
    # 700 shares must be clamped down to 300 shares (50% participation)
    assert decision.order.qty <= 300  # participation cap respected


def test_min_stop_pct_cushion_prevents_micro_stops():
    """Verify that min_stop_pct (0.50%) forces at least 50 bps stop cushion when reject_sub_floor_stops=False."""
    cfg = RiskConfig(min_stop_pct=0.50, reject_sub_floor_stops=False)
    rm = RiskManager(cfg, MarketClock(always_open=True))

    ctx = AccountContext(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
    )

    # $200 stock with microscopic 10-cent stop (0.05% stop)
    sig = Signal(
        symbol="CRWD",
        action=SignalAction.ENTER_LONG,
        price=200.00,
        stop_loss=199.90,  # 0.05% stop
        confidence=0.8,
        strategy="rsi2_reversion",
    )
    bars = _make_bars(n=40, base_px=200.0, volume=5000.0)
    decision = rm.evaluate_entry(sig, ctx, bars)
    assert decision.approved is True
    # Stop loss must be adjusted to at least 0.50% ($1.00 cushion) -> 199.00
    assert decision.order.stop_loss <= 199.00


def test_sub_floor_stop_rejected_with_exact_reason():
    """Verify that sub-floor stop geometry is rejected by default with explicit diagnostic reason (P0-1)."""
    cfg = RiskConfig(min_stop_pct=0.60)
    rm = RiskManager(cfg, MarketClock(always_open=True))

    ctx = AccountContext(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
    )

    sig = Signal(
        symbol="CRWD",
        action=SignalAction.ENTER_LONG,
        price=200.00,
        stop_loss=199.90,  # 0.05% stop vs 0.60% minimum floor ($1.20)
        confidence=0.8,
        strategy="rsi2_reversion",
    )
    bars = _make_bars(n=40, base_px=200.0, volume=5000.0)
    decision = rm.evaluate_entry(sig, ctx, bars)
    assert decision.approved is False
    assert "below minimum floor" in decision.reason


def test_rsi2_reversion_breathing_room_and_vwap_alignment():
    """Verify RSI2 reversion's 1.25x ATR / 0.35% stop, 1.5R geometry, VWAP alignment.

    Research spec (was 2.0x ATR / 0.60% / 2.5R): the dip thesis is wrong
    quickly or not at all, so the stop tightened and the target is the
    1.5R move normalization actually delivers.
    """
    strat = Rsi2Reversion()
    ctx = StrategyContext(position=None, equity=100_000.0, regime=None, now=NOW)

    # Case 1: Oversold dip in Uptrend (Above VWAP) -> Generates Long
    # Close = 101.0, Open = 100.8 (Green bar), VWAP = 100.0, ATR = 1.0
    bars_bull = _make_bars(n=80, base_px=101.0, atr=1.0, vwap=100.0)
    bars_bull.loc[bars_bull.index[-1], "open"] = 100.8
    bars_bull.loc[bars_bull.index[-1], "close"] = 101.0
    bars_bull.loc[bars_bull.index[-1], "rsi2"] = 3.0
    bars_bull.loc[bars_bull.index[-2], "rsi2"] = 4.0
    bars_bull["ema50"] = [95.0 + i * 0.05 for i in range(len(bars_bull))]  # rising EMA50 slope

    sig_bull = strat.on_bar(ctx, "CRWD", bars_bull)
    assert sig_bull is not None
    assert sig_bull.action == SignalAction.ENTER_LONG
    # Stop is exactly 1.25 * ATR below entry (the 0.35% floor, 0.3535,
    # does not bind here): 101.0 - 1.25 = 99.75, and the target is
    # exactly 1.5R above entry: 101.0 + 1.5 * 1.25 = 102.875.
    assert sig_bull.stop_loss == pytest.approx(99.75)
    assert sig_bull.take_profit == pytest.approx(102.875)

    # Case 1b: Tiny ATR -> the 0.35% minimum-stop floor binds instead.
    # Close = 100.10, ATR = 0.10 (effective ATR capped at 1.5x = 0.15,
    # so 1.25x ATR = 0.1875 < 0.35% of 100.10 = 0.35035).
    bars_floor = _make_bars(n=80, base_px=100.10, atr=0.10, vwap=100.0)
    bars_floor.loc[bars_floor.index[-1], "open"] = 100.0
    bars_floor.loc[bars_floor.index[-1], "close"] = 100.10
    bars_floor.loc[bars_floor.index[-1], "rsi2"] = 3.0
    bars_floor.loc[bars_floor.index[-2], "rsi2"] = 4.0
    bars_floor["ema50"] = [95.0 + i * 0.05 for i in range(len(bars_floor))]
    sig_floor = strat.on_bar(ctx, "PANW", bars_floor)
    assert sig_floor is not None
    assert sig_floor.action == SignalAction.ENTER_LONG
    assert sig_floor.stop_loss == pytest.approx(100.10 - 100.10 * 0.0035)

    # Case 2: Falling knife below VWAP (Close = 99.0 < VWAP 100.0) -> Must NOT generate Long!
    bars_bear = _make_bars(n=80, base_px=99.0, atr=1.0, vwap=100.0)
    bars_bear.loc[bars_bear.index[-1], "open"] = 98.8
    bars_bear.loc[bars_bear.index[-1], "close"] = 99.0
    bars_bear.loc[bars_bear.index[-1], "rsi2"] = 3.0
    sig_bear = strat.on_bar(ctx, "CRWD", bars_bear)
    assert sig_bear is None, "RSI2 dip-buy must be rejected when price is below VWAP"
