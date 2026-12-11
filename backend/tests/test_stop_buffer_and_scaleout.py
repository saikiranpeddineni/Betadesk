import pytest
from datetime import datetime, timezone
import pandas as pd
import numpy as np
from app.strategies.trend_pullback import TrendPullback
from app.strategies.rsi_reversion import Rsi2Reversion
from app.strategies.base import StrategyContext
from app.core.domain import SignalAction, Regime, Position

def test_trend_pullback_stop_buffer():
    strat = TrendPullback()
    assert strat.params.get("stop_atr_buffer") == 0.25  # swing buffer

    n = 60
    closes = np.linspace(100, 110, n)
    # Give the last bar a pullback and green bounce candle taking out prev_high
    closes[-2] = 109.2
    closes[-1] = 109.8
    df = pd.DataFrame({
        "open": closes - 0.2,
        "high": closes + 0.5,
        "low": closes - 0.5,
        "close": closes,
        "volume": [1000.0] * n,
        "er20": [0.6] * n,
        "ema20": closes - 0.2,
        "ema50": closes - 1.0,
        "rsi14": [50.0] * n,
        "vol_z": [0.5] * n,
        "atr14": [1.0] * n,
        "vwap": closes - 0.5,
    }, index=pd.date_range("2026-09-21 14:00", periods=n, freq="1min", tz="UTC"))
    
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=datetime(2026, 9, 21, 14, 59, tzinfo=timezone.utc),
    )
    sig = strat.on_bar(ctx, "TEST", df)
    if sig is not None and sig.action == SignalAction.ENTER_LONG:
        risk = sig.price - sig.stop_loss
        # Swing stop capped at 1.25 ATR (atr14=1.0 here)
        assert 0 < risk <= 1.25, f"Expected swing risk <= 1.25, got {risk}"

def test_rsi_reversion_scaleout():
    strat = Rsi2Reversion(params={"scale_out_half": True})
    
    # Position with qty >= 2 (should scale out half)
    pos_multi = Position(
        symbol="TEST",
        qty=10,
        avg_entry_price=100.0,
        market_price=103.6,
        stop_loss=98.0,
        strategy="rsi2_reversion",
    )
    pos_multi.initial_qty = 10
    
    # Create bars where RSI2 is normalized (>80) and profit >= 1.75 ATR
    n = 75
    idx = pd.date_range("2026-09-21 13:00", periods=n, freq="1min", tz="UTC")
    closes = np.full(n, 100.0)
    closes[-1] = 103.6  # 1.8R vs 2.0 risk: clears 1.75R profit gate
    rsi2s = np.full(n, 50.0)
    rsi2s[-1] = 85.0
    df = pd.DataFrame({
        "open": closes - 0.5,
        "high": closes + 1.0,
        "low": closes - 1.0,
        "close": closes,
        "volume": [1000.0] * n,
        "rsi2": rsi2s,
        "ema50": [99.0] * n,
        "atr14": [1.0] * n,
    }, index=idx)
    
    ctx = StrategyContext(
        position=pos_multi,
        equity=100000.0,
        regime=Regime.RANGE,
        now=datetime(2026, 9, 21, 14, 1, tzinfo=timezone.utc),
    )
    sig = strat.on_bar(ctx, "TEST", df)
    assert sig is not None
    assert sig.action == SignalAction.SCALE_OUT_HALF
    assert "bank 50%" in sig.reason or "scale out" in sig.reason

    # Single-share position (qty=1) should do full exit
    pos_single = Position(
        symbol="TEST",
        qty=1,
        avg_entry_price=100.0,
        market_price=103.0,
        stop_loss=98.0,
        strategy="rsi2_reversion",
    )
    pos_single.initial_qty = 1
    ctx_single = StrategyContext(
        position=pos_single,
        equity=100000.0,
        regime=Regime.RANGE,
        now=datetime(2026, 9, 21, 14, 1, tzinfo=timezone.utc),
    )
    sig_single = strat.on_bar(ctx_single, "TEST", df)
    assert sig_single is not None
    assert sig_single.action == SignalAction.EXIT


def test_settings_entry_block_windows_and_runner_params(monkeypatch):
    monkeypatch.setenv("ENTRY_BLOCK_WINDOWS", "11:30-13:30,15:00-16:00")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BANK_1R", "1")
    monkeypatch.setenv("BOT_GREEN_FLOOR_R", "0.50")

    from app.config import Settings
    s = Settings()
    assert s.entry_block_windows == "11:30-13:30,15:00-16:00"
    assert s.bot_ladder_arm_r == 1.5
    assert s.bot_bank_1r is True
    assert s.bot_green_floor_r == 0.50

    rc = s.risk_config()
    assert rc.entry_block_windows == "11:30-13:30,15:00-16:00"

