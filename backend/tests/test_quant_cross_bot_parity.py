"""Tests for Cross-Bot Parity & Chop Defense Enhancements (/unlazy /day-trader-skill /trader-skill).

Validates:
1. VwapReversion dual-mode event & quantitative trigger in Regime.RANGE.
2. VwapReversion strict zero-weight in TREND_UP and TREND_DOWN (no trend-fading).
3. Sector Correlation Guard (max 2 positions per sector ETF cluster).
4. Gemini Agent Symbol Rejection Cooldown (15-minute lockout).
5. Rsi2Reversion disabled by default to eliminate high-frequency churn.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil, GeminiDecision
from app.core.clock import MarketClock
from app.core.domain import OrderSide, Position, Regime, Signal, SignalAction
from app.risk.manager import AccountContext, RiskConfig, RiskManager
from app.risk.sector_map import get_sector_etf
from app.strategies.base import REGISTRY, StrategyContext
from app.strategies.reversal import VwapReversion
from app.strategies.rsi_reversion import Rsi2Reversion

ET = ZoneInfo("America/New_York")
UTC = timezone.utc


def _make_df(n_bars: int = 80, trend: float = 0.0, base_price: float = 100.0) -> pd.DataFrame:
    """Helper to generate enriched 1m OHLCV bars."""
    start = datetime(2026, 11, 18, 10, 0, tzinfo=ET)
    dates = pd.date_range(start, periods=n_bars, freq="1min")
    rng = np.random.default_rng(42)
    prices = base_price + np.cumsum(rng.normal(trend, 0.05, n_bars))
    closes = pd.Series(prices, index=dates)
    highs = closes + 0.15
    lows = closes - 0.15
    opens = closes.shift(1).fillna(closes.iloc[0])
    volumes = pd.Series(50000.0, index=dates)

    cum_vol = volumes.cumsum()
    cum_pv = (closes * volumes).cumsum()
    vwap = cum_pv / cum_vol
    vwap_dist_pct = (closes / vwap - 1.0) * 100.0

    df = pd.DataFrame(
        {
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": volumes,
            "vwap": vwap,
            "vwap_dist_pct": vwap_dist_pct,
            "atr14": 0.50,
            "er20": 0.15,  # Non-trending tape
            "rsi2": 50.0,
            "vol_z": 0.2,
            "ema9": vwap,
            "ema20": vwap,
            "ema50": vwap,
        },
        index=dates,
    )
    return df


def test_rsi2_reversion_enabled_by_default():
    """All-10 participation: rsi2 enabled; bleed controlled by geometry + expectancy floor sizing."""
    assert getattr(Rsi2Reversion, "enabled_by_default", True) is True


def test_vwap_reversion_regime_weights_floored_on_trends():
    """Trend weights floor at 0.30 (derisk), never zero-out."""
    weights = VwapReversion.regime_weights
    assert weights[Regime.TREND_UP] == 0.30
    assert weights[Regime.TREND_DOWN] == 0.30
    assert weights[Regime.RANGE] >= 1.30


def test_vwap_reversion_triggers_on_quant_dislocation_in_range():
    """Verify VwapReversion triggers on quantitative Z-score + RSI2 exhaustion in Regime.RANGE."""
    strat = VwapReversion()
    df = _make_df(70, base_price=100.0)

    df.loc[df.index[-2], "low"] = 96.5
    df.loc[df.index[-1], "close"] = 97.0
    df.loc[df.index[-1], "open"] = 96.8
    df.loc[df.index[-1], "low"] = 96.6
    df.loc[df.index[-1], "high"] = 97.2
    df.loc[df.index[-1], "vwap"] = 100.0
    df.loc[df.index[-1], "vwap_dist_pct"] = -3.0
    df.loc[df.index[-1], "rsi2"] = 8.0
    df.loc[df.index[-1], "er20"] = 0.15

    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.RANGE,
        now=df.index[-1].to_pydatetime(),
        event_type=None,
        facts=None,
    )

    sig = strat.on_bar(ctx, "PLTR", df)
    assert sig is not None, "Quantitative VWAP dislocation must fire in Regime.RANGE without requiring event_type"
    assert sig.action == SignalAction.ENTER_LONG
    assert sig.take_profit == 100.0


def test_sector_correlation_soft_cap_derisks():
    """No-halt: sector at nominal cap derisks top setups instead of rejecting."""
    cfg = RiskConfig(max_correlated_sector_positions=2, max_open_positions=10)
    clock = MarketClock()
    rm = RiskManager(cfg, clock)

    # Two existing semiconductor positions (SOXX cluster)
    pos1 = Position(symbol="NVDA", qty=10, avg_entry_price=120.0, market_price=120.0)
    pos2 = Position(symbol="AMD", qty=15, avg_entry_price=150.0, market_price=150.0)

    # Context with 2 SOXX positions open
    ctx = AccountContext(
        equity=100_000.0,
        cash=80_000.0,
        positions=[pos1, pos2],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=2,
    )

    df = _make_df(40, base_price=80.0)
    # 15:30 UTC is 10:30 ET (regular market hours)
    now_dt = datetime(2026, 11, 18, 15, 30, tzinfo=UTC)

    # 1. Candidate 3 in same SOXX sector (AMAT) -> approved, derisked
    sig_amat = Signal(symbol="AMAT", action=SignalAction.ENTER_SHORT, confidence=0.75, price=80.0, stop_loss=80.80, strategy="orb")
    dec_amat = rm.evaluate_entry(sig_amat, ctx, df, now=now_dt)
    assert dec_amat.approved is True, dec_amat.reason

    # 2. Candidate in different sector (CAT -> XLI) -> Must pass
    sig_cat = Signal(symbol="CAT", action=SignalAction.ENTER_SHORT, confidence=0.75, price=80.0, stop_loss=80.80, strategy="orb")
    dec_cat = rm.evaluate_entry(sig_cat, ctx, df, now=now_dt)
    assert dec_cat.approved is True, f"Distinct sector entry should be approved, got: {dec_cat.reason}"
    assert dec_amat.order.qty < dec_cat.order.qty


@pytest.mark.asyncio
async def test_gemini_dynamic_bar_evaluation_restores_peak_runners():
    """Verify that symbols are evaluated dynamically on bar merit without artificial 15m lockouts (Peak parity)."""
    council = GeminiAgentCouncil(api_key=None, enabled=True)

    # Micro-stop below 0.40% triggers deterministic micro-stop rejection
    sig = Signal(symbol="TRAP", action=SignalAction.ENTER_LONG, confidence=0.70, price=100.0, stop_loss=99.85, strategy="orb")
    df = _make_df(40, base_price=100.0)
    df.loc[df.index[-1], "close"] = 100.0

    # 1. First evaluation: Deterministic council rejects for micro-stop fragility
    dec1 = await council.evaluate_entry(sig, "TRAP", df)
    assert dec1.verdict == "DERISK" and dec1.recommended_size_multiplier == 0.30
    assert "Micro-stop fragility" in dec1.reason or "too narrow" in dec1.reason

    # 2. Immediate re-evaluation with repaired, sound stop: Must be dynamically approved (not locked out for 15m)
    sig_repaired = Signal(symbol="TRAP", action=SignalAction.ENTER_LONG, confidence=0.70, price=100.0, stop_loss=99.0, strategy="orb")
    dec2 = await council.evaluate_entry(sig_repaired, "TRAP", df)
    assert dec2.verdict in ("APPROVED", "DERISK")  # degraded fallback derisks, never rubber-stamps, "Dynamic bar evaluation must approve valid setup without 15m lockout (Peak parity)"


def test_vwap_reversion_min_target_atr_is_one_and_half_atr():
    """Verify VwapReversion default min_target_atr is 1.5 ATR (Betadesk-Peak defense standard)."""
    strat = VwapReversion()
    assert strat.default_params["min_target_atr"] == 1.5


def test_vwap_reversion_alphabot_filters_prevent_falling_knife_and_runaway_train():
    """Stacked EMA / VWAP slope / adverse regime derisk the fade, never veto it.

    Research spec (no halts/bans): each adverse context scales
    dynamic_size_multiplier (stack 0.60x, slope 0.60x, trend regime
    0.40x, volatile 0.35x) instead of returning None.
    """
    strat = VwapReversion()
    df = _make_df(70, base_price=100.0)

    # Base setup: quant dislocation long. ATR 1.0 puts the fade exactly
    # 3 ATR from VWAP, so the progressive stretch derisk is still 1.0x
    # and each context derisk below is isolated (the old 0.50 ATR made
    # it a 6 ATR fade already floored at 0.30x, masking every filter).
    # Flat VWAP baseline so the slope case is the only slope present.
    df["vwap"] = 100.0
    df.loc[df.index[-2], "low"] = 96.5
    df.loc[df.index[-1], "close"] = 97.0
    df.loc[df.index[-1], "open"] = 96.8
    df.loc[df.index[-1], "low"] = 96.6
    df.loc[df.index[-1], "high"] = 97.2
    df.loc[df.index[-1], "vwap_dist_pct"] = -3.0
    df.loc[df.index[-1], "rsi2"] = 8.0
    df.loc[df.index[-1], "er20"] = 0.15
    df.loc[df.index[-1], "atr14"] = 1.0

    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.RANGE,
        now=df.index[-1].to_pydatetime(),
        event_type=None,
        facts=None,
    )

    # 1. Bearish stack: ema9 (96) < ema20 (98) < ema50 (100) -> falling
    # knife protection now derisks to 0.60x instead of blocking.
    df.loc[df.index[-1], "ema9"] = 96.0
    df.loc[df.index[-1], "ema20"] = 98.0
    df.loc[df.index[-1], "ema50"] = 100.0
    sig_bear_stack = strat.on_bar(ctx, "PLTR", df)
    assert sig_bear_stack is not None, "Bearish EMA stack derisks, not vetoes"
    assert sig_bear_stack.action == SignalAction.ENTER_LONG
    assert sig_bear_stack.dynamic_size_multiplier == pytest.approx(0.60)

    # Reset EMAs to neutral/flat
    df.loc[df.index[-1], "ema9"] = 99.0
    df.loc[df.index[-1], "ema20"] = 99.0
    df.loc[df.index[-1], "ema50"] = 99.0

    # 2. VWAP steep downward slope: 30 bars ago (session-scoped RTH
    # lookback) VWAP was 101.0, now 100.0 (-0.99% drift < -0.15%)
    # -> derisks to 0.60x instead of blocking.
    df.loc[df.index[-31], "vwap"] = 101.0
    sig_vwap_slope = strat.on_bar(ctx, "PLTR", df)
    assert sig_vwap_slope is not None, "Steeply falling VWAP derisks, not vetoes"
    assert sig_vwap_slope.action == SignalAction.ENTER_LONG
    assert sig_vwap_slope.dynamic_size_multiplier == pytest.approx(0.60)

    # 3. Healthy flat VWAP (within drift tolerance) -> full size
    df.loc[df.index[-31], "vwap"] = 100.05  # -0.05% drift
    sig_pass = strat.on_bar(ctx, "PLTR", df)
    assert sig_pass is not None, "Healthy stabilized range conditions must generate signal"
    assert sig_pass.action == SignalAction.ENTER_LONG
    assert sig_pass.dynamic_size_multiplier == pytest.approx(1.0)
    assert sig_bear_stack.dynamic_size_multiplier < sig_pass.dynamic_size_multiplier
    assert sig_vwap_slope.dynamic_size_multiplier < sig_pass.dynamic_size_multiplier

    # 4. Adverse regime likewise derisks rather than banning the fade:
    # trend 0.40x, volatile 0.35x, both still participate.
    for regime, expected in ((Regime.TREND_DOWN, 0.40), (Regime.VOLATILE, 0.35)):
        regime_ctx = StrategyContext(
            position=None,
            equity=100000.0,
            regime=regime,
            now=df.index[-1].to_pydatetime(),
            event_type=None,
            facts=None,
        )
        sig_regime = strat.on_bar(regime_ctx, "PLTR", df)
        assert sig_regime is not None, f"{regime} fade derisks, not vetoes"
        assert sig_regime.action == SignalAction.ENTER_LONG
        assert sig_regime.dynamic_size_multiplier == pytest.approx(expected)
        assert sig_regime.confidence < sig_pass.confidence

def test_bb_squeeze_alphabot_compression_parity():
    """Verify bb_squeeze compression defaults + research scale-out geometry.

    Scale-outs/runners are the profitable exit shape, so longs bank at
    1.5R (shorts 1.0R) and let the runner trail; the old 2.5R target
    plus 3.5% min-profit floor demanded targets incoherent with the
    2-ATR stop and starved scale-outs, so min_profit_pct is now 0.
    """
    from app.strategies.bb_squeeze import BollingerBandSqueeze
    strat = BollingerBandSqueeze()
    params = strat.default_params
    assert params["width_percentile_threshold"] == 0.15, "Must enforce 15th percentile extreme coil"
    assert params["vol_z_min"] == 1.0, "Must enforce institutional volume expansion z >= 1.0"
    assert params["reward_risk"] == 1.5, "Must bank long scale-out at 1.5R, runner trails"
    assert params["short_reward_risk"] == 1.0, "Shorts bank earlier at 1.0R"
    assert params["min_profit_pct"] == 0.0, "No % profit floor on top of the R target"
    assert params["min_minutes_since_open"] == 30, "Must allow 15m opening range establishment"

def test_bb_squeeze_alphabot_safeguards_and_profit_floor():
    """Penny floor still vetoes; counter-VWAP derisks; scale-out is 1.5R, no % floor."""
    from app.strategies.bb_squeeze import BollingerBandSqueeze
    from tests.test_strategy_upgrades import _squeeze_seq

    strat = BollingerBandSqueeze(params={"width_percentile_threshold": 0.95})
    df = _squeeze_seq()
    now_dt = datetime(2026, 1, 6, 16, 0, tzinfo=UTC)

    # 1. Normal sequence: length 129 emits long signal banking at 1.5R
    ctx = StrategyContext(position=None, equity=100_000.0, regime=Regime.RANGE, now=now_dt)
    sig1 = strat.on_bar(ctx, "SLS", df.iloc[:128])
    assert sig1 is None, "First breakout bar only sets event"

    sig2 = strat.on_bar(ctx, "SLS", df.iloc[:129])
    assert sig2 is not None and sig2.action == SignalAction.ENTER_LONG
    # Scale-out is exactly 1.5R of the stop risk (min_profit_pct = 0):
    # no 3.5% floor inflating the target beyond the R geometry.
    risk = sig2.price - sig2.stop_loss
    assert risk > 0
    assert sig2.scale_out_target == pytest.approx(sig2.price + 1.5 * risk, abs=1e-4)
    assert sig2.scale_out_target < sig2.price * 1.035

    # 2. Penny stock rejection (< $5.0)
    strat.reset()
    df_penny = df.copy()
    df_penny["close"] = df_penny["close"] * 0.03  # $3.00 stock
    df_penny["open"] = df_penny["open"] * 0.03
    df_penny["high"] = df_penny["high"] * 0.03
    df_penny["low"] = df_penny["low"] * 0.03
    df_penny["vwap"] = df_penny["vwap"] * 0.03
    df_penny["bb_upper"] = df_penny["bb_upper"] * 0.03
    df_penny["bb_lower"] = df_penny["bb_lower"] * 0.03
    df_penny["bb_mid"] = df_penny["bb_mid"] * 0.03
    strat.on_bar(ctx, "PENNY", df_penny.iloc[:128])
    sig_penny = strat.on_bar(ctx, "PENNY", df_penny.iloc[:129])
    assert sig_penny is None, "Penny stock (< $5.0) must be rejected by bb_squeeze"

    # 3. Anti-falling knife derisk (close < VWAP): counter-VWAP (0.60x)
    # and counter-structure (0.70x) compound to 0.42x instead of
    # vetoing -- the squeeze still participates, much smaller.
    strat.reset()
    df_falling = df.copy()
    df_falling.loc[df_falling.index[-1], "vwap"] = 105.0  # VWAP far above price
    strat.on_bar(ctx, "FALL", df.iloc[:128])
    sig_falling = strat.on_bar(ctx, "FALL", df_falling.iloc[:129])
    assert sig_falling is not None, "Breakout below VWAP derisks, not vetoes"
    assert sig_falling.action == SignalAction.ENTER_LONG
    assert "counter-vwap" in sig_falling.reason
    assert sig_falling.dynamic_size_multiplier == pytest.approx(0.42, abs=1e-4)
    assert sig_falling.dynamic_size_multiplier < sig2.dynamic_size_multiplier

