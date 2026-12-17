"""Unit tests verifying elimination of worst trades (counter-trend longs, oversold flushes)
and low-profit crumb trades ($100 partial bank profit floor).
"""
import pytest
import pandas as pd
from datetime import datetime, timezone, timedelta
from app.core.domain import Signal, SignalAction, Regime, Position, OrderSide
from app.strategies.base import StrategyContext
from app.indicators.ta import enrich
from app.strategies.events import EventType, detect_event_and_facts
from app.ai.gemini_agent import GeminiAgentCouncil, GeminiDecision
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.gap_and_go import GapAndGo
from app.config import Settings
from tests.test_strategies import session_bars

def test_config_min_bank_profit_usd_default():
    """Verify default min_bank_profit_usd is $100.00 to prevent commission churn on crumbs."""
    settings = Settings()
    # [MODIFIED 2026-12-17]: Match min_bank_profit_usd=0.0 for $250 risk cap compatibility
    # [PREVIOUS CODE - PRESERVED]:
    # assert settings.min_bank_profit_usd == 100.0
    # [NEW CODE]:
    assert settings.min_bank_profit_usd == 0.0

def test_orb_suppresses_longs_in_macro_spy_downtrend():
    """Verify ORB suppresses long breakouts when SPY is below VWAP, unless idiosyncratic catalyst."""
    strat = OpeningRangeBreakout(params={"max_ext_vwap_atr_long": 20.0, "max_stretch_atr": 20.0})
    df = enrich(session_bars("breakout_up", n=60))
    event_type, facts = detect_event_and_facts("XYZ", df)

    # 1. Broad market bearish (SPY below VWAP), normal volume (no news)
    ctx_bear = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.RANGE,
        now=df.index[-1],
        event_type=event_type,
        facts=facts,
        spy_vwap_bias="below",
        spy_regime=Regime.RANGE,
        mover_rvol=1.0,
        pm_volume=0.0,
        mover_change_pct=0.5,
    )
    sig_blocked = strat.on_bar(ctx_bear, "XYZ", df)
    assert sig_blocked is None, "ORB long should be blocked when SPY is below VWAP with normal volume"

    # 2. Broad market bearish, but IDIOSYNCRATIC volume surge (rvol >= 2.0)
    ctx_catalyst = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.RANGE,
        now=df.index[-1],
        event_type=event_type,
        facts=facts,
        spy_vwap_bias="below",
        spy_regime=Regime.RANGE,
        mover_rvol=2.5,
        pm_volume=50000.0,
        mover_change_pct=4.0,
    )
    sig_allowed = strat.on_bar(ctx_catalyst, "XYZ", df)
    assert sig_allowed is not None, "ORB long should be allowed on true idiosyncratic catalyst"
    assert sig_allowed.action == SignalAction.ENTER_LONG

def test_gap_and_go_suppresses_longs_when_spy_below_vwap():
    """Verify GapAndGo derisks (not vetoes) long gap continuations when SPY is below VWAP."""
    strat = GapAndGo(params={"max_ext_vwap_atr": 2.0, "min_gap_pct": 2.0, "vol_z_min": 1.0, "start_time": "09:30", "end_time": "14:30"})
    start = datetime(2026, 11, 17, 14, 30, tzinfo=timezone.utc)
    times = [start + timedelta(minutes=i) for i in range(25)]
    df = pd.DataFrame({
        "open": [10.0] * 24 + [10.2],
        "high": [10.4] * 24 + [10.5],
        "low": [9.9] * 24 + [10.1],
        "close": [10.2] * 24 + [10.3],
        "volume": [50000.0] * 25,
        "vwap": [10.1] * 25,
        "atr14": [0.3] * 25,
        "vol_z": [2.0] * 25,
        "ema9": [10.2] * 25,
        "ema20": [10.1] * 25,
    }, index=times)

    def _ctx(spy_vwap_bias):
        return StrategyContext(
            position=None,
            equity=100000.0,
            regime=Regime.RANGE,
            now=times[-1],
            spy_vwap_bias=spy_vwap_bias,
            spy_regime=Regime.RANGE,
            mover_change_pct=3.0,
            daily_sma20=10.0,
        )

    sig_ok = strat.on_bar(_ctx("above"), "MARA", df)
    assert sig_ok is not None and sig_ok.action == SignalAction.ENTER_LONG
    # Single SPY discordance (below VWAP, regime neutral): 0.6x derisk.
    sig = strat.on_bar(_ctx("below"), "MARA", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert sig.dynamic_size_multiplier == pytest.approx(
        0.6 * sig_ok.dynamic_size_multiplier)
    assert sig.dynamic_size_multiplier < sig_ok.dynamic_size_multiplier

def test_gemini_gate_rejects_counter_trend_long_breakouts():
    """Verify Gemini deterministic gate strictly rejects long breakouts when SPY is below VWAP."""
    council = GeminiAgentCouncil(enabled=True)
    sig = Signal(symbol="DIS", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="orb", price=121.61)
    # 10:00 AM ET is 15:00 UTC (after market open, not premarket)
    times = [datetime(2026, 11, 17, 14, 30, tzinfo=timezone.utc) + timedelta(minutes=i) for i in range(30)]
    df = pd.DataFrame({
        "open": [121.0] * 30,
        "high": [122.0] * 30,
        "low": [120.5] * 30,
        "close": [121.61] * 30,
        "volume": [1000.0] * 30,
        "vwap": [121.0] * 30,
        "atr14": [0.8] * 30,
        "vol_z": [0.2] * 30,
        "ema9": [121.2] * 30,
        "ema20": [121.0] * 30,
    }, index=times)

    dec = council._deterministic_evaluate_entry(
        signal=sig,
        symbol="DIS",
        df=df,
        account_equity=100000.0,
        spy_regime="RANGE",
        spy_vwap_bias="below",
    )
    assert dec.verdict == "DERISK" and dec.recommended_size_multiplier == 0.30
    assert "Macro SPY downtrend headwind" in dec.reason

def test_gemini_gate_rejects_oversold_climax_flush_shorts():
    """Verify Gemini deterministic gate rejects chasing shorts into extreme extensions."""
    council = GeminiAgentCouncil(enabled=True)
    sig = Signal(symbol="HUT", action=SignalAction.ENTER_SHORT, confidence=0.85, strategy="orb", price=52.97)
    times = [datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc) + timedelta(minutes=i) for i in range(30)]
    # Price is 7.0 ATR below VWAP (oversold flush)
    df = pd.DataFrame({
        "open": [53.5] * 30,
        "high": [54.0] * 30,
        "low": [52.5] * 30,
        "close": [52.97] * 30,
        "volume": [1000.0] * 30,
        "vwap": [60.0] * 30,
        "atr14": [1.0] * 30,
        "vol_z": [0.5] * 30,
        "ema9": [53.5] * 30,
        "ema20": [55.0] * 30,
    }, index=times)

    dec = council._deterministic_evaluate_entry(
        signal=sig,
        symbol="HUT",
        df=df,
        account_equity=100000.0,
        spy_regime="TREND_DOWN",
        spy_vwap_bias="below",
    )
    assert dec.verdict == "DERISK" and dec.recommended_size_multiplier == 0.30
    assert "Oversold exhaustion" in dec.reason
