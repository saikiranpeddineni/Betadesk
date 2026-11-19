from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import pytest

from app.core.domain import Regime, SignalAction
from app.strategies.base import REGISTRY, StrategyContext
from app.strategies.pullback_rearm import PullbackRearm


def test_pullback_rearm_registration():
    assert "pullback_rearm" in REGISTRY
    strat_cls = REGISTRY["pullback_rearm"]
    assert issubclass(strat_cls, PullbackRearm)


def test_pullback_rearm_long_signal():
    strat = PullbackRearm(enabled=True)
    strat.reset()

    # Create 40 bars of synthetic data
    # Simulating: Uptrend with EMA20 > VWAP, then 3 bars dip below EMA9, then bar 40 closes above EMA9 with vol_z >= 1.0
    dates = pd.date_range("2026-11-19 09:30", periods=40, freq="1min", tz="America/New_York")
    closes = np.linspace(10.0, 12.0, 40)
    # create dip at bars 36-38
    closes[36] = 11.2
    closes[37] = 11.3
    closes[38] = 11.1
    closes[39] = 11.8  # reclaim!

    df = pd.DataFrame({
        "open": closes - 0.05,
        "high": closes + 0.10,
        "low": closes - 0.10,
        "close": closes,
        "ema9": [11.5] * 40,
        "ema20": [11.0] * 40,
        "vwap": [10.5] * 40,
        "atr14": [0.3] * 40,
        "vol_z": [1.5] * 40,
    }, index=dates)

    now_et = datetime(2026, 11, 19, 10, 15, tzinfo=ZoneInfo("America/New_York"))
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=now_et,
        daily_sma20=10.0,
    )

    sig = strat.on_bar(ctx, "NVD", df)
    assert sig is not None
    assert sig.symbol == "NVD"
    assert sig.action == SignalAction.ENTER_LONG
    assert sig.strategy == "pullback_rearm"
    assert sig.stop_loss < sig.price
    assert sig.take_profit > sig.price


def test_pullback_rearm_short_signal():
    strat = PullbackRearm(enabled=True)
    strat.reset()

    # Create 40 bars of synthetic data
    # Simulating: Downtrend with EMA20 < VWAP, then 3 bars bounce above EMA9, then bar 40 closes below EMA9 with vol_z >= 1.0
    dates = pd.date_range("2026-11-19 09:30", periods=40, freq="1min", tz="America/New_York")
    closes = np.linspace(20.0, 18.0, 40)
    closes[36] = 18.8
    closes[37] = 18.7
    closes[38] = 18.9
    closes[39] = 18.2  # breakdown below EMA9!

    df = pd.DataFrame({
        "open": closes + 0.05,
        "high": closes + 0.10,
        "low": closes - 0.10,
        "close": closes,
        "ema9": [18.5] * 40,
        "ema20": [19.0] * 40,
        "vwap": [19.5] * 40,
        "atr14": [0.4] * 40,
        "vol_z": [1.2] * 40,
    }, index=dates)

    now_et = datetime(2026, 11, 19, 10, 20, tzinfo=ZoneInfo("America/New_York"))
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_DOWN,
        now=now_et,
        daily_sma20=20.0,
    )

    sig = strat.on_bar(ctx, "CRWV", df)
    assert sig is not None
    assert sig.symbol == "CRWV"
    assert sig.action == SignalAction.ENTER_SHORT
    assert sig.strategy == "pullback_rearm"
    assert sig.stop_loss > sig.price
    assert sig.take_profit < sig.price
