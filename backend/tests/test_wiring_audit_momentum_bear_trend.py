"""Wiring audit regressions: momentum / bear_momentum / trend_pullback.

Pins defects found auditing the LIVE path (signal -> pipeline/conflict ->
risk sizing -> position management -> learning inputs):

- scale-out pre-marking made engine suppression permanent and engine
  tranches double-banked; retry while qty unreduced, never after a drop.
- bogus/future/naive opened_at pinned trade age (incubation never
  expired, or was bypassed); first-seen floor fixes both.
- position management died on short/NaN frames and stale state survived
  flat bars; EOD exit must not need indicator warmup.
- inf indicators / naive index / invalid afternoon-derisk times crashed
  or emitted inf geometry (engine swallowed the strategy).
- stale-payload params (atr_stop_mult<=0, derisk_floor>1, inverted RSI)
  emitted wrong-side stops / inflated size.
- trend stop_atr_buffer/max_stop_atr never reached the stop; tight swing
  stops were widened by risk while the 1.2R target stayed on raw risk
  (avg win << avg loss). Momentum/bear same floored-risk alignment.
- bear structural/location/BNF hard vetoes starved participation while
  momentum derisked the same factors.
- confidence ignored derisks, so weak trend pullbacks outranked cleaner
  setups in pipeline conflict and risk quality.
- trend/bear re-emitted the same setup every bar after rejection
  (Dec 11: 1,288 trend signals, 1,164 selection-suppressed).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.core.domain import Position, Regime, SignalAction
from app.strategies.base import StrategyContext
from app.strategies.bear_momentum import BearMomentum
from app.strategies.momentum import MomentumCross
from app.strategies.trend_pullback import TrendPullback

ET = ZoneInfo("America/New_York")
DAY = "2026-01-06"


def ctx(position=None, now=None, **kw):
    return StrategyContext(
        position=position, equity=100_000.0, regime=Regime.TREND_UP,
        now=now or datetime(2026, 1, 6, 11, 0, tzinfo=ET), **kw)


def frame(n=40, start="10:00", **cols):
    rows = {"open": [100.0] * n, "high": [100.6] * n, "low": [99.4] * n,
            "close": [100.0] * n, "volume": [50_000.0] * n,
            "ema9": [100.0] * n, "ema20": [100.0] * n, "ema50": [100.0] * n,
            "vwap": [100.0] * n, "atr14": [0.5] * n, "vol_z": [1.0] * n,
            "macd_hist": [0.1] * n, "rsi14": [60.0] * n, "er20": [0.5] * n}
    rows.update(cols)
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} {start}", tz=ET),
                        periods=n, freq="1min")
    return pd.DataFrame(rows, index=idx)


def set_last(df, col, value, pos=-1):
    df.iloc[pos, df.columns.get_loc(col)] = value
    return df


def momentum_long_frame():
    df = frame(vwap=[99.0] * 40, ema20=[99.5] * 40, ema9=[99.4] * 40)
    set_last(df, "ema9", 99.8)
    set_last(df, "open", 99.9)
    set_last(df, "macd_hist", 0.2)
    return df


def bear_short_frame(**kw):
    df = frame(vwap=[101.0] * 40, ema20=[100.5] * 40, ema9=[100.6] * 40,
               macd_hist=[-0.1] * 40, rsi14=[40.0] * 40, **kw)
    set_last(df, "ema9", 100.4)
    set_last(df, "open", 100.1)
    set_last(df, "macd_hist", -0.2)
    return df


def trend_long_frame():
    n = 30
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 10:30", tz=ET),
                        periods=n, freq="1min")
    df = pd.DataFrame({
        "open": [100.9] * n, "high": [101.3] * n, "low": [100.8] * n,
        "close": [101.2] * n, "volume": [50_000.0] * n,
        "ema9": [101.1] * n, "ema20": [101.0] * n, "ema50": [100.0] * n,
        "vwap": [100.5] * n, "atr14": [1.0] * n, "vol_z": [0.0] * n,
        "er20": [0.5] * n, "rsi14": [50.0] * n}, index=idx)
    return df


# --- param sanitization ---------------------------------------------------

def test_stale_payload_params_cannot_emit_wrong_side_geometry():
    mom = MomentumCross(params={"atr_stop_mult": -2.0, "derisk_floor": 5.0,
                                "rsi_min": 90.0, "rsi_max": 10.0})
    assert mom.params["atr_stop_mult"] >= 0.5
    assert mom.params["derisk_floor"] <= 1.0
    assert mom.params["rsi_max"] > mom.params["rsi_min"]
    sig = mom.on_bar(ctx(), "TEST", momentum_long_frame())
    assert sig is not None and sig.stop_loss < sig.price < sig.scale_out_target
    assert sig.dynamic_size_multiplier <= 1.0

    bear = BearMomentum(params={"atr_stop_mult": 0.0, "derisk_floor": 2.0})
    assert bear.params["atr_stop_mult"] >= 0.5
    sig = bear.on_bar(ctx(), "TEST", bear_short_frame())
    assert sig is not None and sig.scale_out_target < sig.price < sig.stop_loss

    trend = TrendPullback(params={"min_wick_ratio": 5.0, "trail_risk_frac": -1.0})
    assert trend.params["min_wick_ratio"] <= 1.0
    assert trend.params["trail_risk_frac"] > 0


def test_bear_invalid_afternoon_derisk_times_fall_back_not_crash():
    # afternoon_derisk_* are not in base._TIME_PARAM_KEYS: an invalid
    # string used to raise in on_bar on every entry bar.
    bear = BearMomentum(params={"afternoon_derisk_start": "99:99",
                                "afternoon_derisk_floor_time": "bogus"})
    assert bear.params["afternoon_derisk_start"] == "14:30"
    sig = bear.on_bar(ctx(), "TEST", bear_short_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT


# --- finite / tz / warmup robustness --------------------------------------

def test_inf_indicators_and_naive_index_do_not_emit_or_crash():
    df = momentum_long_frame()
    df["atr14"] = math.inf
    assert MomentumCross().on_bar(ctx(), "TEST", df) is None

    df = trend_long_frame()
    df["atr14"] = math.inf
    assert TrendPullback().on_bar(ctx(), "TEST", df) is None

    naive = momentum_long_frame()
    naive.index = naive.index.tz_localize(None)
    sig = MomentumCross().on_bar(ctx(), "TEST", naive)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def test_position_eod_exit_without_indicator_warmup():
    # 5 bars, NaN indicators: EOD flatten must still fire.
    df = frame(n=5, start="15:51", ema9=[math.nan] * 5, ema20=[math.nan] * 5,
               macd_hist=[math.nan] * 5, rsi14=[math.nan] * 5)
    for strat, name in ((MomentumCross(), "momentum"),
                        (BearMomentum(), "bear_momentum"),
                        (TrendPullback(), "trend_pullback")):
        pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                       market_price=100.0, strategy=name)
        sig = strat.on_bar(ctx(position=pos), "TEST", df)
        assert sig is not None and sig.action == SignalAction.EXIT, name
        assert "End of day" in sig.reason


def test_stale_state_cleared_on_short_flat_frame():
    mom = MomentumCross()
    mom._scaled_out.add(("TEST", datetime(2026, 1, 6).date()))
    mom._vwap_fade_count["TEST"] = 2
    assert mom.on_bar(ctx(), "TEST", frame(n=5)) is None
    assert mom._scaled_out == set() and mom._vwap_fade_count == {}


# --- scale-out retry / double-bank ----------------------------------------

def _mom_pos(qty=10, initial=10):
    return Position(symbol="TEST", qty=qty, initial_qty=initial,
                    avg_entry_price=100.0, market_price=106.0,
                    strategy="momentum", stop_loss=98.0,
                    opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))


def test_momentum_scale_out_retries_after_engine_suppression():
    strat = MomentumCross()
    strat._set_target("TEST", 105.0, risk=2.0)
    df = frame(close=[106.0] * 40, vwap=[104.0] * 40)
    sig = strat.on_bar(ctx(position=_mom_pos()), "TEST", df)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    # Same bar re-evaluation: no duplicate.
    assert strat.on_bar(ctx(position=_mom_pos()), "TEST", df) is None
    # Next bar, qty unreduced (engine suppressed/vetoed): retry.
    df2 = frame(start="10:01", close=[106.0] * 40, vwap=[104.0] * 40)
    sig2 = strat.on_bar(ctx(position=_mom_pos()), "TEST", df2)
    assert sig2 is not None and sig2.action == SignalAction.SCALE_OUT_HALF
    # Qty actually dropped (engine tranche banked): never re-bank.
    df3 = frame(start="10:02", close=[106.0] * 40, vwap=[104.0] * 40)
    sig3 = strat.on_bar(ctx(position=_mom_pos(qty=5, initial=5)), "TEST", df3)
    assert sig3 is None or sig3.action != SignalAction.SCALE_OUT_HALF


def test_bear_breakeven_scale_retries_and_never_double_banks():
    strat = BearMomentum()
    pos = Position(symbol="TEST", qty=-10, initial_qty=-10,
                   avg_entry_price=100.0, market_price=97.0,
                   strategy="bear_momentum", stop_loss=103.0, initial_risk=2.0,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    df = frame(close=[97.0] * 40, vwap=[98.0] * 40)
    sig = strat.on_bar(ctx(position=pos), "TEST", df)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    df2 = frame(start="10:01", close=[97.0] * 40, vwap=[98.0] * 40)
    sig2 = strat.on_bar(ctx(position=pos), "TEST", df2)
    assert sig2 is not None and sig2.action == SignalAction.SCALE_OUT_HALF
    pos2 = Position(symbol="TEST", qty=-5, initial_qty=-5,
                    avg_entry_price=100.0, market_price=97.0,
                    strategy="bear_momentum", stop_loss=100.0, initial_risk=2.0,
                    opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    df3 = frame(start="10:02", close=[97.0] * 40, vwap=[98.0] * 40)
    sig3 = strat.on_bar(ctx(position=pos2), "TEST", df3)
    assert sig3 is None or sig3.action != SignalAction.SCALE_OUT_HALF


# --- trade age -------------------------------------------------------------

def test_future_or_naive_opened_at_does_not_bypass_incubation():
    df = frame(vwap=[101.0] * 40, ema20=[100.0] * 40, ema9=[100.1] * 40,
               atr14=[1.0] * 40)
    set_last(df, "ema9", 99.9)  # crossed down, VWAP lost
    now = datetime(2026, 1, 6, 11, 0, tzinfo=ET)
    for opened in (now + timedelta(hours=2), datetime(2026, 1, 6, 10, 55)):
        pos = Position(symbol="TEST", qty=10, initial_qty=10,
                       avg_entry_price=100.0, market_price=100.0,
                       strategy="momentum", stop_loss=95.0, opened_at=opened)
        assert MomentumCross().on_bar(
            ctx(position=pos, now=now), "TEST", df) is None


def test_bogus_fresh_opened_at_age_accrues_from_first_seen():
    # Alpaca rebuild: opened_at=now on every call. Age must still accrue
    # from when the strategy first saw the position, so the trend fade
    # incubation eventually expires.
    strat = TrendPullback()
    df = frame(close=[98.0] * 40, vwap=[100.0] * 40, atr14=[1.0] * 40)
    t0 = datetime(2026, 1, 6, 11, 0, tzinfo=ET)
    sig = None
    for i in range(12):
        now = t0 + timedelta(minutes=i)
        pos = Position(symbol="TEST", qty=10, initial_qty=10,
                       avg_entry_price=100.0, market_price=98.0,
                       strategy="trend_pullback", opened_at=now)
        sig = strat.on_bar(ctx(position=pos, now=now), "TEST", df.shift(i, freq="min"))
    assert sig is not None and sig.action == SignalAction.EXIT
    assert "Close < VWAP" in sig.reason


def test_trend_short_fade_reason_is_directional():
    strat = TrendPullback()
    df = frame(close=[102.0] * 40, vwap=[100.0] * 40, atr14=[1.0] * 40)
    pos = Position(symbol="TEST", qty=-10, initial_qty=-10,
                   avg_entry_price=100.0, market_price=102.0,
                   strategy="trend_pullback",
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    sig = None
    for i in range(3):
        sig = strat.on_bar(ctx(position=pos), "TEST", df.shift(i, freq="min"))
    assert sig is not None and "Close > VWAP + 0.85 ATR" in sig.reason


# --- geometry: floored executable risk -------------------------------------

def test_trend_tight_swing_stop_floored_to_executable_risk():
    df = trend_long_frame()
    df["atr14"] = 0.2
    df["low"] = 101.1
    set_last(df, "low", 101.05)
    sig = TrendPullback().on_bar(ctx(), "TEST", df)
    assert sig is not None
    risk = sig.price - sig.stop_loss
    # Risk manager widens to >=max(0.6 ATR, 0.45% price); target must be
    # 1.2R of THAT risk, not of the raw tight swing distance.
    assert risk >= max(0.6 * 0.2, 0.0045 * sig.price) - 1e-9
    assert sig.scale_out_target == pytest.approx(sig.price + 1.2 * risk)


def test_trend_max_stop_atr_and_buffer_params_reach_stop():
    df = trend_long_frame()
    sig = TrendPullback(params={"max_stop_atr": 0.5}).on_bar(ctx(), "TEST", df)
    assert sig is not None
    assert sig.price - sig.stop_loss <= 0.5 * 1.0 + 1e-9 or \
        sig.price - sig.stop_loss == pytest.approx(max(0.6, 0.0045 * sig.price))


def test_momentum_bear_risk_floor_on_low_vol_names():
    df = momentum_long_frame()
    df["atr14"] = 0.05
    df["high"] = 100.05
    df["low"] = 99.95
    sig = MomentumCross().on_bar(ctx(), "TEST", df)
    assert sig is not None
    risk = sig.price - sig.stop_loss
    assert risk >= 0.0045 * sig.price - 1e-9
    assert (sig.scale_out_target - sig.price) / risk == pytest.approx(2.5)


# --- bear derisks instead of vetoes ----------------------------------------

def test_bear_structural_uptrend_derisks_not_vetoes():
    df = bear_short_frame()
    df["ema20"] = 102.0  # structural uptrend: ema20 > vwap 101
    set_last(df, "ema9", 101.9)
    set_last(df, "ema9", 102.1, pos=-2)
    sig = BearMomentum().on_bar(ctx(), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT
    assert sig.dynamic_size_multiplier < 1.0


def test_bear_bnf_panic_derisks_not_vetoes():
    sig = BearMomentum().on_bar(
        ctx(daily_sma20=130.0), "TEST", bear_short_frame())
    assert sig is not None and sig.dynamic_size_multiplier <= 0.45


# --- confidence grading + emission dedup -----------------------------------

def test_confidence_graded_by_derisk():
    clean = MomentumCross().on_bar(ctx(), "TEST", momentum_long_frame())
    adverse = MomentumCross().on_bar(
        ctx(spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN),
        "TEST", momentum_long_frame())
    assert clean is not None and adverse is not None
    assert adverse.dynamic_size_multiplier < clean.dynamic_size_multiplier
    assert adverse.confidence < clean.confidence


def test_trend_emission_dedup_same_setup():
    strat = TrendPullback()
    df = trend_long_frame()
    sig = strat.on_bar(ctx(), "TEST", df)
    assert sig is not None
    # Same setup next bar (rejected downstream): no re-emission.
    df2 = trend_long_frame()
    df2.index = df2.index + pd.Timedelta(minutes=1)
    assert strat.on_bar(ctx(), "TEST", df2) is None
    # After the 10m cooldown a fresh pullback emits again.
    df3 = trend_long_frame()
    df3.index = df3.index + pd.Timedelta(minutes=11)
    assert strat.on_bar(ctx(), "TEST", df3) is not None


def test_bear_emission_dedup_same_setup():
    strat = BearMomentum()
    assert strat.on_bar(ctx(), "TEST", bear_short_frame()) is not None
    df2 = bear_short_frame()
    df2.index = df2.index + pd.Timedelta(minutes=1)
    assert strat.on_bar(ctx(), "TEST", df2) is None
    df3 = bear_short_frame()
    df3.index = df3.index + pd.Timedelta(minutes=6)
    assert strat.on_bar(ctx(), "TEST", df3) is not None


def test_trend_reset_clears_target_lifecycle_state():
    strat = TrendPullback()
    strat._pending_targets["TEST"] = 105.0
    strat._target_state["TEST"] = "pending"
    strat._entry_risk["TEST"] = 2.0
    strat.reset()
    assert strat._pending_targets == {}
    assert strat._target_state == {}
    assert strat._entry_risk == {}
