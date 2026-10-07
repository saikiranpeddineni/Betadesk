"""Unit tests for premarket analysis and trading functionality.

Validates:
1. ta.extract_premarket_levels: accurate PMH, PML, PM volume, PM VWAP
2. MarketClock: premarket detection (04:00-09:30 ET), allow_premarket flag
3. RiskManager: premarket entry gates, liquidity/spread validation, limit order forcing
4. GapAndGo: PMH and PML breakout confirmation and confidence scaling
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderRequest, OrderSide, OrderType, Signal, SignalAction
from app.indicators.ta import extract_premarket_levels
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.gap_and_go import GapAndGo

ET = ZoneInfo("America/New_York")


# -----------------------------------------------------------------------------
# 1. Indicator Level Extraction Tests
# -----------------------------------------------------------------------------

def test_extract_premarket_levels_empty():
    res = extract_premarket_levels(pd.DataFrame())
    assert res["pm_high"] is None
    assert res["pm_low"] is None
    assert res["pm_volume"] == 0.0
    assert res["pm_vwap"] is None
    assert res["pm_bars"] == 0


def test_extract_premarket_levels_accurate():
    # Build a 1-minute series spanning 08:00 to 10:00 ET on 2026-10-07
    d = date(2026, 10, 7)
    start_dt = datetime(2026, 10, 7, 8, 0, tzinfo=ET)
    periods = 120  # 120 minutes -> 08:00 to 10:00 ET
    times = [start_dt + timedelta(minutes=i) for i in range(periods)]
    idx = pd.DatetimeIndex([t.astimezone(UTC) for t in times])

    # Construct synthetic bars: 08:00 to 09:29 ET has high up to 105.0, low down to 98.0
    highs = [100.0 + (i * 0.05) if i < 90 else 120.0 for i in range(periods)]  # 90 bars in premarket
    lows = [98.0 + (i * 0.02) if i < 90 else 115.0 for i in range(periods)]
    closes = [99.0 + (i * 0.03) for i in range(periods)]
    opens = [99.0 + (i * 0.03) for i in range(periods)]
    volumes = [1000.0 for _ in range(periods)]

    df = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes},
        index=idx,
    )

    res = extract_premarket_levels(df, session_date=d)
    assert res["pm_bars"] == 90
    assert res["pm_high"] == pytest.approx(100.0 + 89 * 0.05, 0.01)
    assert res["pm_low"] == pytest.approx(98.0, 0.01)
    assert res["pm_volume"] == pytest.approx(90000.0, 1.0)
    assert res["pm_vwap"] is not None
    assert res["pm_low"] <= res["pm_vwap"] <= res["pm_high"]


# -----------------------------------------------------------------------------
# 2. MarketClock Extended Hours Tests
# -----------------------------------------------------------------------------

def test_market_clock_premarket():
    clock = MarketClock(always_open=False)

    # 08:30 ET on a Wednesday (2026-10-07)
    pm_time = datetime(2026, 10, 7, 8, 30, tzinfo=ET).astimezone(UTC)
    assert clock.is_premarket(pm_time) is True
    assert clock.is_open(pm_time, allow_premarket=False) is False
    assert clock.is_open(pm_time, allow_premarket=True) is True
    assert clock.in_entry_window(15, pm_time, allow_premarket=False) is False
    assert clock.in_entry_window(15, pm_time, allow_premarket=True) is True

    # 10:00 ET (regular session)
    reg_time = datetime(2026, 10, 7, 10, 0, tzinfo=ET).astimezone(UTC)
    assert clock.is_premarket(reg_time) is False
    assert clock.is_open(reg_time, allow_premarket=False) is True
    assert clock.is_open(reg_time, allow_premarket=True) is True

    # Weekend (Sunday)
    wknd_time = datetime(2026, 10, 4, 8, 30, tzinfo=ET).astimezone(UTC)
    assert clock.is_premarket(wknd_time) is False
    assert clock.is_open(wknd_time, allow_premarket=True) is False


# -----------------------------------------------------------------------------
# 3. RiskManager Premarket Gating Tests
# -----------------------------------------------------------------------------

def test_risk_manager_premarket_gating():
    clock = MarketClock(always_open=False)
    pm_time = datetime(2026, 10, 7, 8, 30, tzinfo=ET).astimezone(UTC)

    # By default, enable_premarket_trading is False
    cfg_default = RiskConfig(enable_premarket_trading=False, no_entry_minutes_before_close=10)
    rm_default = RiskManager(cfg_default, clock)
    sig = Signal(symbol="NVDA", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="gap_and_go", reason="test", price=100.0, stop_loss=98.0)

    decision_pre = rm_default.is_entry_permitted(sig, now=pm_time)
    assert decision_pre.approved is False
    assert "premarket trading disabled" in decision_pre.reason

    # When enable_premarket_trading is True
    cfg_active = RiskConfig(
        enable_premarket_trading=True,
        premarket_min_volume=20000.0,
        premarket_max_spread_pct=0.75,
        no_entry_minutes_before_close=10,
    )
    rm_active = RiskManager(cfg_active, clock)

    decision_pre_ok = rm_active.is_entry_permitted(sig, now=pm_time)
    assert decision_pre_ok.approved is True

    # Test evaluate_entry volume rejection
    ctx = AccountContext(
        equity=100000.0,
        cash=100000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100000.0,
        peak_equity=100000.0,
        day_trades_today=0,
        buying_power=400000.0,
        is_paper=True,
    )

    # Construct bars with low premarket volume (5,000 shares < 20,000 floor)
    idx = pd.date_range("2026-10-07 08:00", periods=10, freq="1min", tz=ET).tz_convert(UTC)
    bars_low_vol = pd.DataFrame(
        {"open": [100.0]*10, "high": [100.2]*10, "low": [99.8]*10, "close": [100.1]*10, "volume": [500.0]*10},
        index=idx,
    )
    dec_low_vol = rm_active.evaluate_entry(sig, ctx, bars_low_vol, now=pm_time)
    assert dec_low_vol.approved is False
    assert "premarket cumulative volume" in dec_low_vol.reason

    # Construct bars with high volume (50,000 shares) and valid spread
    bars_good = pd.DataFrame(
        {"open": [100.0]*10, "high": [100.2]*10, "low": [99.8]*10, "close": [100.1]*10, "volume": [5000.0]*10},
        index=idx,
    )
    dec_good = rm_active.evaluate_entry(sig, ctx, bars_good, now=pm_time)
    assert dec_good.approved is True
    assert dec_good.order is not None
    assert dec_good.order.order_type == OrderType.LIMIT  # Forced to LIMIT in premarket


# -----------------------------------------------------------------------------
# 4. GapAndGo Premarket Confirmation Tests
# -----------------------------------------------------------------------------

def test_gap_and_go_pmh_confirmation():
    strat = GapAndGo({"use_premarket_levels": True, "start_time": "09:30"})

    # Setup bar df
    d = date(2026, 10, 7)
    idx = pd.date_range("2026-10-07 09:30", periods=15, freq="1min", tz=ET).tz_convert(UTC)
    df = pd.DataFrame(
        {
            "open": [104.0] * 15,
            "high": [106.0] * 15,
            "low": [103.5] * 15,
            "close": [105.5] * 15,
            "vwap": [103.0] * 15,
            "ema9": [104.5] * 15,
            "ema20": [103.5] * 15,
            "vol_z": [2.0] * 15,
            "atr14": [1.0] * 15,
        },
        index=idx,
    )

    # Strategy context with PMH at 105.0 (close is 105.5 >= PMH)
    sctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=MagicMock(),
        now=idx[-1].to_pydatetime(),
        mover_change_pct=4.5,
        pm_high=105.0,
        pm_low=98.0,
        pm_volume=150000.0,
    )

    sig = strat.on_bar(sctx, "TSLA", df)
    assert sig is not None
    assert sig.action == SignalAction.ENTER_LONG
    assert "above PMH $105.00" in sig.reason
    assert sig.confidence >= 0.70
    # Dynamic target expansion for >= 100k PM volume: 4.0R
    expected_stop = max(103.5 - 0.5 * 1.0, 105.5 - 1.5 * 1.0)  # max(103.0, 104.0) = 104.0
    expected_risk = 105.5 - expected_stop  # 1.5
    assert sig.scale_out_target == pytest.approx(105.5 + 4.0 * expected_risk, 0.01)


def test_gap_and_go_pmh_resistance_trap():
    strat = GapAndGo({"use_premarket_levels": True, "start_time": "09:30"})
    idx = pd.date_range("2026-10-07 09:30", periods=15, freq="1min", tz=ET).tz_convert(UTC)
    df = pd.DataFrame(
        {
            "open": [104.0] * 15,
            "high": [104.9] * 15,
            "low": [103.5] * 15,
            "close": [104.8] * 15,
            "vwap": [103.0] * 15,
            "ema9": [104.5] * 15,
            "ema20": [103.5] * 15,
            "vol_z": [2.0] * 15,
            "atr14": [1.0] * 15,  # 0.35 * atr = 0.35; PMH is 105.0; dist is 0.20 < 0.35
        },
        index=idx,
    )

    sctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=MagicMock(),
        now=idx[-1].to_pydatetime(),
        mover_change_pct=4.5,
        pm_high=105.0,
        pm_low=98.0,
        pm_volume=150000.0,
    )

    # Should be rejected because it is trapped within 0.20 of PMH (< 0.35 ATR)
    sig = strat.on_bar(sctx, "TSLA", df)
    assert sig is None


def test_gemini_premarket_trap_and_breakout_rules():
    from app.ai.gemini_agent import GeminiAgentCouncil

    council = GeminiAgentCouncil(enabled=True)
    idx = pd.date_range("2026-10-07 08:00", periods=120, freq="1min", tz=ET).tz_convert(UTC)

    # Bars: PM high is 105.0
    highs = [100.0 + (i * 0.05) if i < 90 else 104.8 for i in range(120)]
    lows = [98.0 for _ in range(120)]
    closes = [99.0 + (i * 0.03) if i < 90 else 104.8 for i in range(120)]  # close at 104.8, PMH at 104.45
    opens = [99.0 for _ in range(120)]
    volumes = [2000.0 for _ in range(120)]
    atr14 = [1.0 for _ in range(120)]
    vwap = [102.0 for _ in range(120)]
    ema9 = [104.0 for _ in range(120)]
    ema20 = [103.0 for _ in range(120)]
    vol_z = [1.5 for _ in range(120)]
    rsi14 = [60.0 for _ in range(120)]

    df = pd.DataFrame(
        {
            "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes,
            "atr14": atr14, "vwap": vwap, "ema9": ema9, "ema20": ema20, "vol_z": vol_z, "rsi14": rsi14,
        },
        index=idx,
    )

    sig_trap = Signal(
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="Breakout",
        price=104.3,  # within 0.15 of PMH (104.45) -> trapped
        stop_loss=102.5,
    )

    # Telemetry should detect premarket levels
    t = council._extract_entry_telemetry(sig_trap, "AAPL", df, 100000.0, None, None, 0.0)
    assert t["pm_high"] is not None
    assert t["pm_volume"] > 0

    # Test clean breakout
    sig_breakout = Signal(
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="Breakout",
        price=106.0,  # well above PMH
        stop_loss=104.0,
    )
    df.iloc[-1, df.columns.get_loc("close")] = 106.0
    dec = council._deterministic_evaluate_entry(sig_breakout, "AAPL", df, 100000.0, None, None, 0.0)
    assert dec.verdict == "APPROVED"
    assert dec.trap_risk == "LOW"
    assert dec.recommended_size_multiplier == 1.0


def test_news_breakout_pmh_guard_and_expansion():
    from app.strategies.news_breakout import NewsBreakout
    from app.strategies.events import EventType

    strat = NewsBreakout({"reward_risk": 2.0, "start_time": "09:30"})
    idx = pd.date_range("2026-10-07 09:30", periods=20, freq="1min", tz=ET).tz_convert(UTC)
    df = pd.DataFrame(
        {
            "open": [100.0] * 20,
            "high": [108.0] * 20,
            "low": [99.5] * 20,
            "close": [107.5] * 20,
            "vwap": [102.0] * 20,
            "atr14": [1.0] * 20,
        },
        index=idx,
    )

    facts = MagicMock()
    facts.volume_z = 2.5
    facts.distance_from_open_pct = 7.5
    facts.gap_pct = 5.0
    facts.is_accepted = True

    sctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=MagicMock(),
        now=idx[-1].to_pydatetime(),
        pm_high=105.0,  # close is 107.5 > PMH 105.0
        pm_low=98.0,
        pm_volume=80000.0,
        event_type=EventType.SHOCK,
        facts=facts,
    )

    sig = strat.on_bar(sctx, "MDB", df)
    assert sig is not None
    assert sig.action == SignalAction.ENTER_LONG
    assert "cleared PMH" in sig.reason
    # Target should be expanded to 3.25R
    expected_risk = 1.25 * 1.0  # atr_stop_mult is 1.25
    assert sig.scale_out_target == pytest.approx(107.5 + 3.25 * expected_risk, 0.01)


def test_risk_manager_ai_size_multiplier():
    clock = MarketClock(always_open=True)
    cfg = RiskConfig(risk_per_trade_pct=1.0, max_dollar_risk=1000.0)
    rm = RiskManager(cfg, clock)
    ctx = AccountContext(
        equity=100000.0,
        cash=100000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100000.0,
        peak_equity=100000.0,
        day_trades_today=0,
        buying_power=400000.0,
        is_paper=True,
    )
    idx = pd.date_range("2026-10-07 10:00", periods=5, freq="1min", tz=ET).tz_convert(UTC)
    bars = pd.DataFrame(
        {"open": [100.0]*5, "high": [101.0]*5, "low": [99.0]*5, "close": [100.0]*5, "volume": [10000.0]*5, "atr14": [1.0]*5, "vwap": [99.5]*5},
        index=idx,
    )

    # Signal with full 1.0x size multiplier (stop distance 4.0 -> 250 shares, below 350 max_notional cap)
    sig_full = Signal(
        symbol="MSFT",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="Breakout",
        price=100.0,
        stop_loss=96.0,
        ai_size_multiplier=1.0,
    )
    dec_full = rm.evaluate_entry(sig_full, ctx, bars)
    assert dec_full.approved is True
    qty_full = dec_full.order.qty
    assert qty_full == 250

    # Signal with 0.5x size multiplier (DERISK) -> 125 shares
    sig_half = Signal(
        symbol="MSFT",
        action=SignalAction.ENTER_LONG,
        confidence=0.75,
        strategy="orb",
        reason="Borderline",
        price=100.0,
        stop_loss=96.0,
        ai_size_multiplier=0.5,
    )
    dec_half = rm.evaluate_entry(sig_half, ctx, bars)
    assert dec_half.approved is True
    qty_half = dec_half.order.qty
    assert qty_half == 125

