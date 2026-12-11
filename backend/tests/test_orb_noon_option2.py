from datetime import datetime
import numpy as np
import pandas as pd
import pytest

from app.core.domain import Regime, SignalAction
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts
from app.strategies.orb import OpeningRangeBreakout


def test_orb_noon_option2_idiosyncratic_mover_passes():
    strat = OpeningRangeBreakout(params={
        "block_lunch": True,
        "entry_cutoff_time": "11:00",
        "allow_idiosyncratic_noon_breakouts": True,
        "noon_min_vol_z": 1.2,
        "regime_adaptive_continuation": True,
    })
    strat.reset()

    # 160 bars from 09:30 to 12:10 ET (inside lunch block 11:45 - 12:45)
    dates = pd.date_range("2026-11-19 09:30", periods=160, freq="1min", tz="America/New_York")
    
    # Establish a clear 15m opening range between 50.0 and 52.0
    highs = [51.5] * 160
    lows = [50.0] * 160
    closes = [51.0] * 160
    opens = [50.5] * 160
    
    # For first 15 bars, range high is 52.0
    highs[:15] = [52.0] * 15
    lows[:15] = [50.0] * 15
    
    # Breakout at 12:10 ET (bar 159) above 52.0 to 54.0
    closes[-2] = 52.5  # acceptance above OR high (long-confirmation)
    closes[-1] = 54.0
    highs[-1] = 54.5
    lows[-1] = 53.5
    opens[-1] = 53.0

    df = pd.DataFrame({
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "vwap": [53.0] * 160,
        "atr14": [0.5] * 160,
        "vol_z": [1.8] * 159 + [2.5],  # institutional volume
        "volume": [100000.0] * 160,
    }, index=dates)

    event, facts = detect_event_and_facts("NVD", df)
    
    now_et = dates[-1].to_pydatetime()
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=now_et,
        spy_regime=Regime.RANGE,  # SPY is choppy at lunch
        mover_bias="gainer",
    )
    ctx.event_type = event
    ctx.facts = facts

    sig = strat.on_bar(ctx, "NVD", df)
    assert sig is not None
    assert sig.symbol == "NVD"
    assert sig.action == SignalAction.ENTER_LONG


def test_orb_noon_option2_low_volume_chop_blocked():
    strat = OpeningRangeBreakout(params={
        "block_lunch": True,
        "entry_cutoff_time": "11:00",
        "allow_idiosyncratic_noon_breakouts": True,
        "noon_min_vol_z": 1.2,
        "regime_adaptive_continuation": True,
    })
    strat.reset()

    # 160 bars with low volume vol_z = 0.3
    dates = pd.date_range("2026-11-19 09:30", periods=160, freq="1min", tz="America/New_York")
    highs = [51.5] * 160
    lows = [50.0] * 160
    closes = [51.0] * 160
    opens = [50.5] * 160
    
    highs[:15] = [52.0] * 15
    lows[:15] = [50.0] * 15
    
    closes[-1] = 54.0
    highs[-1] = 54.5
    lows[-1] = 53.5
    opens[-1] = 53.0

    df = pd.DataFrame({
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "vwap": [51.0] * 160,
        "atr14": [0.5] * 160,
        "vol_z": [0.3] * 160,  # Low volume chop!
        "volume": [10000.0] * 160,
    }, index=dates)

    event, facts = detect_event_and_facts("AAPL", df)
    
    now_et = dates[-1].to_pydatetime()
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=now_et,
        spy_regime=Regime.RANGE,
        mover_bias=None,
    )
    ctx.event_type = event
    ctx.facts = facts

    sig = strat.on_bar(ctx, "AAPL", df)
    # Must be blocked by lunch/chop defense!
    assert sig is None
