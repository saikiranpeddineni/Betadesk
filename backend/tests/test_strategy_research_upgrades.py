"""Research-upgrade tests for bb_squeeze + trend_pullback derisk logic.

DB context: bb -$732 (shorts -$1,826 vs longs +$1,094), trend_pullback
-$889; scale-outs/runners profitable. Policy: no halts/bans/vetoes --
quality disagreements scale size via dynamic_size_multiplier.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.core.domain import Position, Regime, SignalAction
from app.strategies.base import StrategyContext
from app.strategies.bb_squeeze import BollingerBandSqueeze
from app.strategies.trend_pullback import TrendPullback

ET = ZoneInfo("America/New_York")
DAY = "2026-01-06"


def _ctx(now, regime=Regime.RANGE, position=None, **kw):
    return StrategyContext(position=position, equity=100_000.0, regime=regime,
                           now=now, **kw)


# ---------------------------------------------------------------------------
# bb_squeeze helpers
# ---------------------------------------------------------------------------

def _bb_frame(start="10:00", n=40, last=None, session_open=100.0, **cols):
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} {start}", tz=ET), periods=n, freq="1min")
    rows = {
        "open": [100.0] * n, "high": [100.6] * n, "low": [99.4] * n,
        "close": [100.0] * n, "volume": [50_000.0] * n,
        "bb_upper": [101.0] * n, "bb_lower": [99.0] * n, "bb_mid": [100.0] * n,
        # widening width -> no fresh squeeze event overwrites the seeded one
        "bb_width": list(np.linspace(0.01, 0.05, n)),
        "vol_z": [2.0] * n, "atr14": [1.0] * n, "vwap": [100.5] * n,
        "ema20": [101.0] * n,
    }
    rows.update(cols)
    df = pd.DataFrame(rows, index=idx)
    df.iloc[0, df.columns.get_loc("open")] = session_open
    for key, value in (last or {}).items():
        df.iloc[-1, df.columns.get_loc(key)] = value
    return df


def _bb_signal(df, sides=("long",), params=None, **ctx_kw):
    strat = BollingerBandSqueeze(params=params)
    for side in sides:
        strat._set_event("TEST", side, df.index[-2], None)
    now = df.index[-1].to_pydatetime()
    return strat.on_bar(_ctx(now, **ctx_kw), "TEST", df)


_LONG_LAST = {"open": 101.0, "high": 101.4, "low": 100.9, "close": 101.2}
_SHORT_LAST = {"open": 99.0, "high": 99.1, "low": 98.6, "close": 98.8,
               "vwap": 99.5, "ema20": 99.0}


def test_bbtrend_research_bb_defaults_scaleout_and_no_profit_floor():
    assert BollingerBandSqueeze.default_params["min_profit_pct"] == 0.0
    assert BollingerBandSqueeze.default_params["reward_risk"] == 1.5
    sig = _bb_signal(_bb_frame(last=_LONG_LAST))
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    risk = sig.price - sig.stop_loss
    assert sig.scale_out_target == pytest.approx(sig.price + 1.5 * risk)
    # no incoherent 3.5% floor on top of the R target
    assert sig.scale_out_target < sig.price * 1.035


def test_bbtrend_research_bb_volatile_derisks_not_vetoes():
    df = _bb_frame(last=_LONG_LAST)
    calm = _bb_signal(df)
    volatile = _bb_signal(df, regime=Regime.VOLATILE)
    assert calm is not None and volatile is not None
    assert volatile.dynamic_size_multiplier == pytest.approx(
        0.5 * calm.dynamic_size_multiplier)


def test_bbtrend_research_bb_mover_spy_session_open_derisk():
    df = _bb_frame(last=_LONG_LAST, session_open=102.0)  # close below open
    sig = _bb_signal(df, mover_bias="loser", spy_vwap_bias="below",
                     spy_regime=Regime.TREND_DOWN)
    assert sig is not None  # derisked, not vetoed
    assert sig.dynamic_size_multiplier < 0.3
    assert "counter-mover" in sig.reason and "spy-down" in sig.reason


def test_bbtrend_research_bb_acceptance_inside_band_derisks():
    beyond = _bb_signal(_bb_frame(last=_LONG_LAST))
    inside = _bb_signal(_bb_frame(last={"open": 100.2, "high": 100.7,
                                        "low": 100.1, "close": 100.5,
                                        "vwap": 100.0, "ema20": 100.2}))
    assert beyond is not None and inside is not None
    assert beyond.dynamic_size_multiplier == pytest.approx(1.0)
    assert inside.dynamic_size_multiplier == pytest.approx(0.4)


def test_bbtrend_research_bb_short_base_derisk_rises_with_alignment():
    df = _bb_frame(last=_SHORT_LAST)
    unaligned = _bb_signal(df, sides=("short",))
    aligned = _bb_signal(df, sides=("short",), mover_bias="loser",
                         spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN)
    assert unaligned is not None and aligned is not None
    assert unaligned.action == SignalAction.ENTER_SHORT
    assert unaligned.dynamic_size_multiplier <= 0.6  # ~0.45 base + vol bonus
    assert aligned.dynamic_size_multiplier > unaligned.dynamic_size_multiplier
    # shorts bank earlier than longs (1.0R scale-out)
    risk = unaligned.stop_loss - unaligned.price
    assert unaligned.scale_out_target == pytest.approx(unaligned.price - 1.0 * risk)


def test_bbtrend_research_bb_both_sides_evaluated_better_wins():
    # Both confirmed; price holding below the lower band -> short wins
    # even though the long event was seeded first.
    sig = _bb_signal(_bb_frame(last=_SHORT_LAST), sides=("long", "short"))
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT
    # Long candidate invalid (sub-economic target) -> valid short still fires.
    sig2 = _bb_signal(_bb_frame(last=_LONG_LAST), sides=("long", "short"),
                      params={"reward_risk": 1.2, "min_target_atr": 2.5,
                              "short_reward_risk": 2.0})
    assert sig2 is not None and sig2.action == SignalAction.ENTER_SHORT


def test_bbtrend_research_bb_late_day_taper():
    morning = _bb_signal(_bb_frame(start="10:00", last=_LONG_LAST))
    late = _bb_signal(_bb_frame(start="14:20", last=_LONG_LAST))
    assert morning is not None and late is not None
    assert late.dynamic_size_multiplier < morning.dynamic_size_multiplier
    assert "late-day" in late.reason


def test_bbtrend_research_bb_runner_peak_resets_fade_count():
    strat = BollingerBandSqueeze()
    strat._vwap_fade_count["TEST"] = 2
    df = _bb_frame(last={"open": 100.3, "high": 100.4, "low": 100.0,
                         "close": 100.2, "vwap": 101.0})
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                   market_price=100.2, initial_qty=10, strategy="bb_squeeze",
                   trail_high=101.5,  # peak +1.5 ATR: runner despite retrace
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    sig = strat.on_bar(_ctx(df.index[-1].to_pydatetime(), position=pos), "TEST", df)
    assert sig is None  # runner not killed by VWAP dip
    assert strat._vwap_fade_count["TEST"] == 0


# ---------------------------------------------------------------------------
# trend_pullback helpers
# ---------------------------------------------------------------------------

def _trend_frame(last=None, ema9=None, ema50=None, volume=None, closes=None, **cols):
    n = 30
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 10:30", tz=ET), periods=n, freq="1min")
    close = [101.2] * 18 + [100.9] * 5 + [101.2] * 6 + [101.2]
    rows = {
        "open": [100.9] * n, "high": [101.3] * n, "low": [100.8] * n,
        "close": closes if closes is not None else close,
        "volume": volume if volume is not None else list(np.linspace(100_000, 50_000, n)),
        "ema9": ema9 if ema9 is not None else list(np.linspace(100.5, 101.1, n)),
        "ema20": [101.0] * n,
        "ema50": ema50 if ema50 is not None else [100.0] * n,
        "vwap": [100.5] * n, "atr14": [1.0] * n, "vol_z": [0.0] * n,
        "er20": [0.5] * n, "rsi14": [50.0] * n,
    }
    rows.update(cols)
    df = pd.DataFrame(rows, index=idx)
    df.iloc[-2, df.columns.get_loc("low")] = 100.9
    for key, value in ({"open": 100.9, "high": 101.3, "low": 100.8,
                        "close": 101.2} | (last or {})).items():
        df.iloc[-1, df.columns.get_loc(key)] = value
    return df


def _trend_signal(df, params=None, **ctx_kw):
    ctx_kw.setdefault("regime", Regime.TREND_UP)
    ctx_kw.setdefault("spy_vwap_bias", "above")
    ctx_kw.setdefault("daily_sma20", 90.0)
    return TrendPullback(params=params).on_bar(
        _ctx(df.index[-1].to_pydatetime(), **ctx_kw), "TEST", df)


def test_bbtrend_research_trend_defaults_scaleout_and_tighter_trail():
    assert TrendPullback.default_params["reward_risk"] == 1.2
    sig = _trend_signal(_trend_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    risk = sig.price - sig.stop_loss
    assert risk <= 1.25  # swing stop capped at 1.25 ATR
    assert sig.scale_out_target == pytest.approx(sig.price + 1.2 * risk)
    assert sig.trail_stop_dist < risk  # tighter than full R


def test_bbtrend_research_trend_ema9_slope_derisks_not_vetoes():
    healthy = _trend_signal(_trend_frame())
    falling = _trend_signal(_trend_frame(
        ema9=list(np.linspace(102.5, 101.4, 30))))  # adverse slope, close < ema9
    assert healthy is not None and falling is not None
    assert falling.dynamic_size_multiplier < healthy.dynamic_size_multiplier
    assert "ema9-slope" in falling.reason


def test_bbtrend_research_trend_volume_expansion_derisks_not_vetoes():
    healthy = _trend_signal(_trend_frame())
    climax = _trend_signal(_trend_frame(vol_z=[3.0] * 30))
    assert climax is not None  # expansion welcome, size scaled
    assert climax.dynamic_size_multiplier < healthy.dynamic_size_multiplier


def test_bbtrend_research_trend_wide_stop_inverse_derisk():
    healthy = _trend_signal(_trend_frame())
    wide = _trend_signal(_trend_frame(ema50=[98.0] * 30))
    assert wide is not None  # formerly rejected outright
    # Swing stop no longer widens with EMA50 distance: risk capped
    # at 1.25 ATR regardless of where EMA50 sits.
    assert wide.price - wide.stop_loss <= 1.25


def test_bbtrend_research_trend_pullback_quality_scored():
    healthy = _trend_signal(_trend_frame())
    # Deep dig through support, long duration under EMA20, expanding volume.
    poor = _trend_signal(_trend_frame(
        closes=[100.9] * 29 + [101.2],
        volume=list(np.linspace(50_000, 150_000, 30)),
        last={"low": 98.5}))
    assert poor is not None
    assert poor.dynamic_size_multiplier < healthy.dynamic_size_multiplier
    assert "pullback" in poor.reason


def test_bbtrend_research_trend_trigger_quality_in_confidence():
    weak = _trend_signal(_trend_frame(last={"open": 101.05, "high": 101.25,
                                            "low": 100.95, "close": 101.1}))
    strong = _trend_signal(_trend_frame(last={"open": 100.9, "high": 101.25,
                                              "low": 100.7, "close": 101.2}))
    assert weak is not None and strong is not None
    assert strong.confidence > weak.confidence


def test_bbtrend_research_trend_htf_alignment_multiplier():
    aligned = _trend_signal(_trend_frame())
    adverse = _trend_signal(
        _trend_frame(ema50=list(np.linspace(101.0, 100.0, 30))),
        spy_vwap_bias="below", daily_sma20=110.0)
    assert aligned is not None and adverse is not None
    assert adverse.dynamic_size_multiplier == pytest.approx(
        0.6 * aligned.dynamic_size_multiplier, rel=0.05)
    assert "htf0.60" in adverse.reason
"""ORB + Gap&Go research upgrades (DB-driven, dynamic derisk only).

ORB longs -$15,332 PF 0.58 vs shorts +$269; gap +$303. No halts/vetoes:
adverse context scales Signal.dynamic_size_multiplier instead.
"""


from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.core.domain import Position, Regime, SignalAction
from app.strategies.base import StrategyContext
from app.strategies.events import EventType, MarketFacts
from app.strategies.gap_and_go import GapAndGo
from app.strategies.orb import OpeningRangeBreakout

ET = ZoneInfo("America/New_York")
DAY = "2026-01-06"


def _orbgap_ctx(position=None, regime=Regime.TREND_UP, **kw) -> StrategyContext:
    kw.setdefault("now", datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    return StrategyContext(position=position, equity=100_000.0, regime=regime, **kw)


def _orbgap_frame(rows, start=f"{DAY} 09:30"):
    n = len(next(iter(rows.values())))
    idx = pd.date_range(start=pd.Timestamp(start, tz=ET), periods=n, freq="1min")
    return pd.DataFrame(rows, index=idx)


def _orbgap_facts(dist=1.0, vol_z=2.5):
    return MarketFacts(distance_from_vwap_pct=1.0, distance_from_open_pct=1.0,
                       distance_from_orb_pct=dist, volume_z=vol_z, gap_pct=3.0,
                       is_extended=False, is_rejected=False, is_accepted=True)


def _orbgap_orb_long_frame(prev_close=52.5, pm_close=None):
    n = 30
    closes = [51.0] * n
    closes[-2] = prev_close
    closes[-1] = 53.5
    highs = [52.0] * n
    highs[-1] = 53.8
    lows = [50.0] * n
    lows[-1] = 53.0
    opens = [50.5] * n
    opens[-1] = 52.5
    df = _orbgap_frame({"open": opens, "high": highs, "low": lows, "close": closes,
                        "vwap": [52.5] * n, "atr14": [0.5] * n,
                        "vol_z": [1.8] * (n - 1) + [2.5], "volume": [1e5] * n})
    if pm_close is not None:
        pm = _orbgap_frame({"open": [pm_close], "high": [pm_close], "low": [pm_close],
                            "close": [pm_close], "vwap": [pm_close], "atr14": [0.5],
                            "vol_z": [0.0], "volume": [1e5]}, start=f"{DAY} 08:00")
        df = pd.concat([pm, df])
    return df


def _orbgap_orb_short_frame(prev_close=49.5):
    n = 30
    closes = [51.0] * n
    closes[-2] = prev_close
    closes[-1] = 46.5
    highs = [52.0] * n
    highs[-1] = 47.0
    lows = [50.0] * n
    lows[-1] = 46.2
    opens = [51.5] * n
    opens[-1] = 47.5
    # Start 09:45 so the last bar (10:14) is past early-confirmation window.
    return _orbgap_frame({"open": opens, "high": highs, "low": lows, "close": closes,
                          "vwap": [47.5] * n, "atr14": [0.5] * n,
                          "vol_z": [1.0] * n, "volume": [1e5] * n},
                         start=f"{DAY} 09:45")


def _orbgap_orb_ctx(dist=1.0, vol_z=2.5, **kw):
    kw.setdefault("spy_vwap_bias", "above" if dist > 0 else "below")
    kw.setdefault("spy_regime", Regime.TREND_UP if dist > 0 else Regime.TREND_DOWN)
    kw.setdefault("regime", Regime.TREND_UP if dist > 0 else Regime.TREND_DOWN)
    return _orbgap_ctx(event_type=EventType.EXPANSION,
                       facts=_orbgap_facts(dist, vol_z), **kw)


def _orbgap_pos_frame(close=101.0, vwap=100.0, start=f"{DAY} 10:00", n=5):
    return _orbgap_frame({"open": [close] * n, "high": [close + 0.2] * n,
                          "low": [close - 0.2] * n, "close": [close] * n,
                          "vwap": [vwap] * n, "atr14": [1.0] * n,
                          "vol_z": [1.0] * n, "volume": [1e5] * n}, start=start)


def _orbgap_orb_pos(close=101.0):
    return Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                    market_price=close, strategy="orb", stop_loss=98.0,
                    initial_qty=10)


# --- ORB (1) position management without event_type/facts -------------------

def test_orbgap_orb_eod_exit_without_facts():
    df = _orbgap_pos_frame(close=101.0, start=f"{DAY} 15:51")  # last 15:55
    sig = OpeningRangeBreakout().on_bar(
        _orbgap_ctx(position=_orbgap_orb_pos()), "TEST", df)  # facts/event None
    assert sig is not None and sig.action == SignalAction.EXIT
    assert "End of day" in sig.reason


def test_orbgap_orb_scale_out_without_facts():
    strat = OpeningRangeBreakout()
    strat._set_target("TEST", 102.0, risk=2.0)
    df = _orbgap_pos_frame(close=102.5)
    sig = strat.on_bar(_orbgap_ctx(position=_orbgap_orb_pos(102.5)), "TEST", df)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF


def test_orbgap_orb_vwap_fade_without_facts():
    strat = OpeningRangeBreakout()
    df = _orbgap_pos_frame(close=98.0, vwap=100.0)
    ctx = _orbgap_ctx(position=_orbgap_orb_pos(98.0))
    assert strat.on_bar(ctx, "TEST", df) is None       # fade bar 1 of 2
    sig = strat.on_bar(ctx, "TEST", df.shift(1, freq="min"))
    assert sig is not None and sig.action == SignalAction.EXIT
    assert "Momentum faded" in sig.reason


def test_orbgap_orb_entry_still_requires_facts():
    sig = OpeningRangeBreakout().on_bar(_orbgap_ctx(), "TEST",
                                        _orbgap_orb_long_frame())
    assert sig is None


# --- ORB (2) direction-specific volume floor --------------------------------

def test_orbgap_orb_short_volume_floor_not_dead():
    df = _orbgap_orb_short_frame()
    # vol_z 0.7: below global min_vol_z=1.0 but above short floor 0.5.
    sig = OpeningRangeBreakout().on_bar(_orbgap_orb_ctx(dist=-1.0, vol_z=0.7),
                                        "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT
    # Below the short floor it binds; raising the param binds too.
    assert OpeningRangeBreakout().on_bar(
        _orbgap_orb_ctx(dist=-1.0, vol_z=0.3), "TEST", df) is None
    assert OpeningRangeBreakout(params={"short_volume_z_min": 0.9}).on_bar(
        _orbgap_orb_ctx(dist=-1.0, vol_z=0.7), "TEST", df) is None
    # Longs still use the global floor.
    assert OpeningRangeBreakout().on_bar(
        _orbgap_orb_ctx(dist=1.0, vol_z=0.7), "TEST",
        _orbgap_orb_long_frame()) is None


# --- ORB (3) chop scale-out RANGE only ---------------------------------------

def test_orbgap_orb_chop_scale_range_only_not_volatile():
    # entry 100, stop 98 -> chop target 101.5; close 101.6
    df = _orbgap_pos_frame(close=101.6)
    pos = _orbgap_orb_pos(101.6)
    assert OpeningRangeBreakout().on_bar(
        _orbgap_ctx(position=pos, regime=Regime.VOLATILE), "TEST", df) is None
    sig = OpeningRangeBreakout().on_bar(
        _orbgap_ctx(position=pos, regime=Regime.RANGE), "TEST", df)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    assert "Chop" in sig.reason


def test_orbgap_orb_entry_target_volatile_not_chop_capped():
    df = _orbgap_orb_long_frame()
    vol = OpeningRangeBreakout()
    assert vol.on_bar(_orbgap_orb_ctx(regime=Regime.VOLATILE), "TEST", df) is not None
    rng = OpeningRangeBreakout()
    assert rng.on_bar(_orbgap_orb_ctx(regime=Regime.RANGE), "TEST", df) is not None
    # risk 0.75: VOLATILE gets 2.5R target, RANGE the 0.75R chop target.
    assert vol._targets["TEST"] == pytest.approx(53.5 + 2.5 * 0.75)
    assert rng._targets["TEST"] == pytest.approx(53.5 + 0.75 * 0.75)


# --- ORB (4) acceptance prev-close from RTH frame ----------------------------

def test_orbgap_orb_acceptance_ignores_premarket_close():
    # Premarket close 60 (above OR high 52) must not count as acceptance;
    # prior RTH close 51 is below the range, so size stays derisked.
    df = _orbgap_orb_long_frame(prev_close=51.0, pm_close=60.0)
    sig = OpeningRangeBreakout().on_bar(_orbgap_orb_ctx(vol_z=2.5), "TEST", df)
    assert sig is not None
    assert sig.dynamic_size_multiplier == pytest.approx(0.80)  # no acceptance credit
    df2 = _orbgap_orb_long_frame(prev_close=52.5, pm_close=40.0)
    sig2 = OpeningRangeBreakout().on_bar(_orbgap_orb_ctx(vol_z=2.5), "TEST", df2)
    assert sig2 is not None
    assert sig2.dynamic_size_multiplier == pytest.approx(1.0)


# --- ORB (5) case-normalized state keys --------------------------------------

def test_orbgap_orb_state_keys_case_normalized():
    strat = OpeningRangeBreakout()
    strat._set_target("TEST", 102.0, risk=2.0)
    df = _orbgap_pos_frame(close=102.5)
    ctx = _orbgap_ctx(position=_orbgap_orb_pos(102.5))
    sig = strat.on_bar(ctx, "test", df)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    assert ("TEST", df.index[-1].tz_convert(ET).date()) in strat._scaled_out
    # Same position, other case: must not scale out twice.
    assert strat.on_bar(ctx, "TEST", df) is None

    strat2 = OpeningRangeBreakout()
    fade = _orbgap_pos_frame(close=98.0, vwap=100.0)
    ctx2 = _orbgap_ctx(position=_orbgap_orb_pos(98.0))
    assert strat2.on_bar(ctx2, "test", fade) is None
    sig2 = strat2.on_bar(ctx2, "TEST", fade.shift(1, freq="min"))  # fade count accumulates across case
    assert sig2 is not None and sig2.action == SignalAction.EXIT
    assert set(strat2._vwap_fade_count) == {"TEST"}


# --- ORB (6)+(7) graded confidence + long derisk -----------------------------

def test_orbgap_orb_long_derisk_and_graded_confidence():
    strat = OpeningRangeBreakout()
    assert strat._long_size_multiplier(1.0, False, None) == pytest.approx(0.55)
    assert strat._long_size_multiplier(2.0, True, None) == pytest.approx(1.0)
    assert strat._long_size_multiplier(1.0, True, None) == pytest.approx(0.75)
    lo = strat._graded_confidence(1.0, False, 0.4, True)
    hi = strat._graded_confidence(2.5, True, 0.8, True)
    assert lo < 0.70 < hi and hi != 0.8

    df = _orbgap_orb_long_frame(prev_close=52.5)
    sig = OpeningRangeBreakout().on_bar(
        _orbgap_orb_ctx(vol_z=2.5, rs_score=0.6), "TEST", df)
    assert sig is not None and sig.dynamic_size_multiplier == pytest.approx(1.0)
    assert sig.confidence > 0.80
    weak = OpeningRangeBreakout().on_bar(
        _orbgap_orb_ctx(vol_z=2.0, rs_score=None), "TEST",
        _orbgap_orb_long_frame(prev_close=51.0))
    assert weak is not None
    assert weak.dynamic_size_multiplier == pytest.approx(0.80)
    assert weak.confidence < sig.confidence


def test_orbgap_orb_short_no_base_derisk_graded_confidence():
    df = _orbgap_orb_short_frame()
    sig = OpeningRangeBreakout().on_bar(_orbgap_orb_ctx(dist=-1.0, vol_z=0.7),
                                        "TEST", df)
    assert sig is not None and sig.dynamic_size_multiplier == pytest.approx(1.0)
    strong = OpeningRangeBreakout().on_bar(_orbgap_orb_ctx(dist=-1.0, vol_z=2.5),
                                           "TEST", df)
    assert strong is not None and strong.confidence > sig.confidence


# --- Gap fixtures -------------------------------------------------------------

def _orbgap_gap_frame(gap_pct=3.0, close=103.5, ema9=103.2, ema20=103.0,
                      vwap=103.0, start=f"{DAY} 09:30", n=11):
    day_open = 100.0 * (1 + gap_pct / 100.0)
    prev = _orbgap_frame({"open": [100.0] * 3, "high": [100.5] * 3,
                          "low": [99.5] * 3, "close": [100.0] * 3,
                          "volume": [1e5] * 3, "ema9": [100.0] * 3,
                          "ema20": [100.0] * 3, "vwap": [100.0] * 3,
                          "vol_z": [0.0] * 3, "atr14": [1.0] * 3},
                         start="2026-01-05 15:57")
    rth = _orbgap_frame({"open": [day_open] + [close - 0.3] * (n - 1),
                         "high": [close + 0.1] * n, "low": [close - 0.7] * n,
                         "close": [close - 0.3] * (n - 1) + [close],
                         "volume": [1e5] * n, "ema9": [ema9] * n,
                         "ema20": [ema20] * n, "vwap": [vwap] * n,
                         "vol_z": [2.0] * n, "atr14": [1.0] * n}, start=start)
    return pd.concat([prev, rth])


def _orbgap_gap_ctx(**kw):
    kw.setdefault("spy_vwap_bias", "above")
    kw.setdefault("spy_regime", Regime.TREND_UP)
    kw.setdefault("mover_change_pct", 0.5)
    return _orbgap_ctx(**kw)


# --- Gap (1) true overnight gap priority --------------------------------------

def test_orbgap_gap_true_gap_beats_mover_pct():
    # Intraday mover +8% but true overnight gap only +0.5%: no gap trade.
    df = _orbgap_gap_frame(gap_pct=0.5, close=101.0, ema9=100.8, ema20=100.5,
                           vwap=100.6)
    assert GapAndGo().on_bar(_orbgap_gap_ctx(mover_change_pct=8.0),
                             "TEST", df) is None
    # True gap +3% trades even though intraday % is negative (fade feature
    # derisks to 0.7x instead of masking the gap).
    sig = GapAndGo().on_bar(_orbgap_gap_ctx(mover_change_pct=-2.0),
                            "TEST", _orbgap_gap_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert sig.dynamic_size_multiplier == pytest.approx(0.7)
    # Aligned intraday drift: full size in the sweet-spot gap.
    sig2 = GapAndGo().on_bar(_orbgap_gap_ctx(), "TEST", _orbgap_gap_frame())
    assert sig2 is not None and sig2.dynamic_size_multiplier == pytest.approx(1.0)


# --- Gap (2) wrong-side stop guard --------------------------------------------

def test_orbgap_gap_wrong_side_stop_clamped_and_derisked():
    stop, mult = GapAndGo._guard_stop(100.0, 101.0, 1.0, True)
    assert stop == pytest.approx(99.75) and mult == 0.5
    stop_s, mult_s = GapAndGo._guard_stop(100.0, 99.0, 1.0, False)
    assert stop_s == pytest.approx(100.25) and mult_s == 0.5
    ok, ok_mult = GapAndGo._guard_stop(100.0, 98.5, 1.0, True)
    assert ok == 98.5 and ok_mult == 1.0

    # EMA20 stretched above price would put the raw stop above entry.
    df = _orbgap_gap_frame(ema9=105.2, ema20=105.0)
    sig = GapAndGo().on_bar(_orbgap_gap_ctx(), "TEST", df)
    assert sig is not None and sig.stop_loss < sig.price
    assert sig.stop_loss == pytest.approx(103.5 - 0.25)
    assert sig.dynamic_size_multiplier == pytest.approx(0.5)
    assert sig.trail_stop_dist == pytest.approx(0.25)


# --- Gap (3) SPY concordance derisk, not veto ---------------------------------

def test_orbgap_gap_spy_discordance_derisks_not_vetoes():
    df = _orbgap_gap_frame()
    one = GapAndGo().on_bar(_orbgap_gap_ctx(spy_vwap_bias="below",
                                            spy_regime=Regime.RANGE), "TEST", df)
    assert one is not None
    assert one.dynamic_size_multiplier == pytest.approx(0.6)
    both = GapAndGo().on_bar(_orbgap_gap_ctx(spy_vwap_bias="below",
                                             spy_regime=Regime.TREND_DOWN),
                             "TEST", df)
    assert both is not None
    assert both.dynamic_size_multiplier == pytest.approx(0.4)


# --- Gap (4) time-decay sizing -------------------------------------------------

def test_orbgap_gap_time_decay_sizing():
    assert GapAndGo._time_decay_multiplier(datetime(2026, 1, 6, 10, 45).time()) == 1.0
    assert GapAndGo._time_decay_multiplier(datetime(2026, 1, 6, 12, 30).time()) == pytest.approx(0.30)
    assert GapAndGo._time_decay_multiplier(datetime(2026, 1, 6, 14, 0).time()) == pytest.approx(0.30)
    mid = GapAndGo._time_decay_multiplier(datetime(2026, 1, 6, 11, 37).time())
    assert 0.60 < mid < 0.70
    # With the preset's later end_time, a 12:30 entry still fires, at floor size.
    df = _orbgap_gap_frame(start=f"{DAY} 12:20")  # last bar 12:30
    sig = GapAndGo(params={"end_time": "13:30"}).on_bar(_orbgap_gap_ctx(),
                                                        "TEST", df)
    assert sig is not None
    assert sig.dynamic_size_multiplier == pytest.approx(0.30)


# --- Gap (5) stop_atr_mult param actually used --------------------------------

def test_orbgap_gap_stop_atr_mult_param_used():
    assert GapAndGo.default_params["stop_atr_mult"] == 1.5
    df = _orbgap_gap_frame(ema9=103.2, ema20=101.0)  # EMA stop 100.5, ATR stop binds
    default = GapAndGo().on_bar(_orbgap_gap_ctx(), "TEST", df)
    assert default is not None
    assert default.stop_loss == pytest.approx(103.5 - 1.5)
    tight = GapAndGo(params={"stop_atr_mult": 0.5}).on_bar(_orbgap_gap_ctx(),
                                                            "TEST", df)
    assert tight is not None
    assert tight.stop_loss == pytest.approx(103.5 - 0.5)


# --- Gap (6) gap-size inverted-U ----------------------------------------------

def test_orbgap_gap_size_inverted_u_derisk():
    assert GapAndGo._gap_size_multiplier(2.0, 2.0) == pytest.approx(0.85)
    assert GapAndGo._gap_size_multiplier(4.0, 2.0) == pytest.approx(1.0)
    assert GapAndGo._gap_size_multiplier(6.0, 2.0) == pytest.approx(1.0)
    assert GapAndGo._gap_size_multiplier(9.0, 2.0) == pytest.approx(0.76)
    assert GapAndGo._gap_size_multiplier(-20.0, 2.0) == pytest.approx(0.35)

    df = _orbgap_gap_frame(gap_pct=9.0, close=109.5, ema9=109.2, ema20=109.0,
                           vwap=109.0)
    sig = GapAndGo().on_bar(_orbgap_gap_ctx(), "TEST", df)
    assert sig is not None
    assert sig.dynamic_size_multiplier == pytest.approx(0.76)

# ---------------------------------------------------------------------------
# vwap_reversion / rsi2_reversion research upgrades (appended block;
# unique test_vwap_rsi_research_* names)
# ---------------------------------------------------------------------------
from datetime import datetime as _vr_datetime
from zoneinfo import ZoneInfo as _vr_ZoneInfo

import numpy as _vr_np
import pandas as _vr_pd
import pytest as _vr_pytest

from app.core.domain import OrderSide as _VrOrderSide
from app.core.domain import Position as _VrPosition
from app.core.domain import Regime as _VrRegime
from app.core.domain import SignalAction as _VrSignalAction
from app.strategies.base import StrategyContext as _VrCtx
from app.strategies.entry_intelligence import (
    _entry_location_assessment as _vr_assess,
)
from app.strategies.entry_intelligence import (
    _fade_stretch_multiplier as _vr_fade_mult,
)
from app.strategies.events import EventType as _VrEventType
from app.strategies.events import MarketFacts as _vr_MarketFacts
from app.strategies.reversal import VwapReversion as _VrVwapReversion
from app.strategies.rsi_reversion import Rsi2Reversion as _VrRsi2Reversion

_VR_ET = _vr_ZoneInfo("America/New_York")


def _vr_ctx(regime=_VrRegime.RANGE, position=None, now=None, **kw):
    return _VrCtx(position=position, equity=100_000.0, regime=regime,
                  now=now or _vr_datetime(2026, 1, 6, 11, 0, tzinfo=_VR_ET), **kw)


def _vr_vwap_frame(close=97.0, vwap=100.0, atr=1.0, n=40, end="11:00",
                   vwap_std=None, vol_z=0.0, emas=(99.0, 99.0, 99.0),
                   vwap_series=None, day="2026-01-06"):
    """Fade setup frame: last bar is a wick-rejection reversal bar."""
    idx = _vr_pd.date_range(end=_vr_pd.Timestamp(f"{day} {end}", tz=_VR_ET),
                            periods=n, freq="1min")
    long_side = close < vwap
    rows = {"open": [close] * n, "high": [close + 0.1] * n,
            "low": [close - 0.1] * n, "close": [close] * n,
            "volume": [100_000.0] * n,
            "vwap": list(vwap_series) if vwap_series is not None else [vwap] * n,
            "atr14": [atr] * n, "vol_z": [vol_z] * n,
            "ema9": [emas[0]] * n, "ema20": [emas[1]] * n,
            "ema50": [emas[2]] * n, "rsi2": [50.0] * n, "er20": [0.5] * n}
    if vwap_std is not None:
        rows["vwap_std"] = [vwap_std] * n
    df = _vr_pd.DataFrame(rows, index=idx)
    if long_side:  # green bar, long lower wick, higher low vs prior bar
        df.iloc[-1, df.columns.get_loc("open")] = close - 0.2
        df.iloc[-1, df.columns.get_loc("low")] = close - 0.5
        df.iloc[-2, df.columns.get_loc("low")] = close - 0.6
    else:          # red bar, long upper wick, lower high vs prior bar
        df.iloc[-1, df.columns.get_loc("open")] = close + 0.2
        df.iloc[-1, df.columns.get_loc("high")] = close + 0.5
        df.iloc[-2, df.columns.get_loc("high")] = close + 0.6
    return df


def _vr_vwap_sig(df, regime=_VrRegime.RANGE, dist=-3.0):
    facts = _vr_MarketFacts(distance_from_vwap_pct=dist, distance_from_open_pct=0.0,
                            distance_from_orb_pct=1.0, volume_z=0.0, gap_pct=0.0,
                            is_extended=False, is_rejected=False, is_accepted=True)
    return _VrVwapReversion().on_bar(
        _vr_ctx(regime=regime, event_type=_VrEventType.REVERSAL, facts=facts),
        "TEST", df)


def test_vwap_rsi_research_fade_multiplier_progressive_beyond_3atr():
    # Long fade below VWAP: full size to 3 ATR, then progressive derisk.
    assert _vr_fade_mult(97.0, 100.0, 1.0, _VrOrderSide.BUY) == 1.0
    assert _vr_fade_mult(96.0, 100.0, 1.0, _VrOrderSide.BUY) == _vr_pytest.approx(0.75)
    assert _vr_fade_mult(95.0, 100.0, 1.0, _VrOrderSide.BUY) == _vr_pytest.approx(0.50)
    assert _vr_fade_mult(90.0, 100.0, 1.0, _VrOrderSide.BUY) == _vr_pytest.approx(0.30)
    # Short fade above VWAP mirrors; wrong-side / invalid inputs floor.
    assert _vr_fade_mult(104.0, 100.0, 1.0, _VrOrderSide.SELL) == _vr_pytest.approx(0.75)
    assert _vr_fade_mult(float("nan"), 100.0, 1.0, _VrOrderSide.BUY) == _vr_pytest.approx(0.30)
    # Fade-aware assessment never vetoes on stretch; breakout check still does.
    ok, _ = _vr_assess("TEST", 94.0, 100.0, 1.0, _VrOrderSide.BUY, fade=True)
    assert ok is True
    ok, _ = _vr_assess("TEST", 104.0, 100.0, 1.0, _VrOrderSide.BUY)
    assert ok is False


def test_vwap_rsi_research_regime_derisk_not_veto():
    df = _vr_vwap_frame()
    rng = _vr_vwap_sig(df, regime=_VrRegime.RANGE)
    assert rng is not None and rng.dynamic_size_multiplier == _vr_pytest.approx(1.0)
    for regime, expected in ((_VrRegime.TREND_UP, 0.40), (_VrRegime.TREND_DOWN, 0.40),
                             (_VrRegime.VOLATILE, 0.35)):
        sig = _vr_vwap_sig(df, regime=regime)
        assert sig is not None, regime  # participates, derisked -- not banned
        assert sig.dynamic_size_multiplier == _vr_pytest.approx(expected)
        assert sig.confidence < rng.confidence


def test_vwap_rsi_research_fade_stretch_derisk_applies_in_strategy():
    # 4 ATR below VWAP in RANGE: old breakout location check never fired
    # for fades; now size is 0.75x. 6 ATR floors at 0.30x, still trades.
    sig4 = _vr_vwap_sig(_vr_vwap_frame(close=96.0), dist=-4.0)
    assert sig4 is not None
    assert sig4.dynamic_size_multiplier == _vr_pytest.approx(0.75)
    sig6 = _vr_vwap_sig(_vr_vwap_frame(close=94.0), dist=-6.0)
    assert sig6 is not None
    assert sig6.dynamic_size_multiplier == _vr_pytest.approx(0.30)
    assert sig6.confidence < sig4.confidence


def test_vwap_rsi_research_short_base_derisk_and_graded_confidence():
    long_sig = _vr_vwap_sig(_vr_vwap_frame(close=97.0), dist=-3.0)
    short_sig = _vr_vwap_sig(_vr_vwap_frame(close=103.0), dist=3.0)
    assert short_sig is not None and short_sig.action == _VrSignalAction.ENTER_SHORT
    assert short_sig.dynamic_size_multiplier == _vr_pytest.approx(0.60)
    assert short_sig.confidence < long_sig.confidence
    # Confidence is graded by stretch, not flat: 1.6 ATR < 3 ATR in RANGE.
    near = _vr_vwap_sig(_vr_vwap_frame(close=98.4), dist=-1.6)
    assert near is not None and near.confidence < long_sig.confidence


def test_vwap_rsi_research_vwap_std_z_in_confidence():
    tight = _vr_vwap_sig(_vr_vwap_frame(vwap_std=1.0))   # z = 3.0
    wide = _vr_vwap_sig(_vr_vwap_frame(vwap_std=4.0))    # z = 0.75
    none = _vr_vwap_sig(_vr_vwap_frame())                # no band column
    assert tight.confidence > none.confidence > wide.confidence
    assert "vwap_z" in tight.reason


def test_vwap_rsi_research_slope_session_scoped_rth_only():
    # Prior session VWAP far above today's flat VWAP: the old iloc[-30]
    # lookback crossed sessions and manufactured a steep slope. Today
    # has only 15 RTH bars, flat -- no slope derisk.
    prev = _vr_vwap_frame(close=97.0, vwap=102.0, n=30, end="15:59",
                          day="2026-01-05")
    today = _vr_vwap_frame(close=97.0, vwap=100.0, n=15, end="11:00")
    df = _vr_pd.concat([prev, today])
    sig = _vr_vwap_sig(df)
    assert sig is not None
    assert sig.dynamic_size_multiplier == _vr_pytest.approx(1.0)
    # Genuinely sliding VWAP within today's RTH session derisks to 0.60x.
    sliding = [101.0] * 10 + [100.0] * 30
    sig2 = _vr_vwap_sig(_vr_vwap_frame(vwap_series=sliding))
    assert sig2 is not None
    assert sig2.dynamic_size_multiplier == _vr_pytest.approx(0.60)


def test_vwap_rsi_research_stack_and_vol_climax_derisk_not_veto():
    stacked = _vr_vwap_sig(_vr_vwap_frame(emas=(96.0, 98.0, 100.0)))
    assert stacked is not None
    assert stacked.dynamic_size_multiplier == _vr_pytest.approx(0.60)
    climax = _vr_vwap_sig(_vr_vwap_frame(vol_z=10.0))
    assert climax is not None
    assert climax.dynamic_size_multiplier == _vr_pytest.approx(0.50)


def test_vwap_rsi_research_scale_out_at_vwap_small_gain():
    # +0.1 gain at VWAP vs 1.9 risk / 1.0 ATR: old max(0.8R, 1ATR) gate
    # never banked this; scale-out at the thesis target now fires.
    df = _vr_vwap_frame(close=100.0, vwap=100.0)
    pos = _VrPosition(symbol="TEST", qty=10, avg_entry_price=99.9,
                      market_price=100.0, strategy="vwap_reversion",
                      stop_loss=98.0)
    sig = _VrVwapReversion().on_bar(_vr_ctx(position=pos), "TEST", df)
    assert sig is not None and sig.action == _VrSignalAction.SCALE_OUT_HALF
    # Short mirror.
    pos_s = _VrPosition(symbol="TEST", qty=-10, avg_entry_price=100.1,
                        market_price=100.0, strategy="vwap_reversion",
                        stop_loss=102.0)
    sig_s = _VrVwapReversion().on_bar(_vr_ctx(position=pos_s), "TEST", df)
    assert sig_s is not None and sig_s.action == _VrSignalAction.SCALE_OUT_HALF


# --- RSI2 -------------------------------------------------------------------

def _vr_rsi_frame(close=100.0, rsi2=3.0, atr=1.0, vwap=99.95, ema20=100.5,
                  ema50=(98.0, 99.0), end="11:00", red=False, first_open=None):
    n = 75
    idx = _vr_pd.date_range(end=_vr_pd.Timestamp(f"2026-01-06 {end}", tz=_VR_ET),
                            periods=n, freq="1min")
    df = _vr_pd.DataFrame({
        "open": [close - 0.1] * n, "high": [close + 0.05] * n,
        "low": [close - 0.05] * n, "close": [close] * n,
        "volume": [100_000.0] * n, "vwap": [vwap] * n,
        "ema9": [close] * n, "ema20": [ema20] * n,
        "ema50": _vr_np.linspace(ema50[0], ema50[1], n),
        "atr14": [atr] * n, "rsi2": [rsi2] * n, "vol_z": [0.0] * n,
    }, index=idx)
    if red:
        df.iloc[-1, df.columns.get_loc("open")] = close + 0.1
        df.iloc[-1, df.columns.get_loc("high")] = close + 0.15
        df.iloc[-2, df.columns.get_loc("high")] = close + 0.3  # lower high
    else:
        df.iloc[-2, df.columns.get_loc("low")] = close - 0.3   # higher low
    if first_open is not None:
        df.iloc[0, df.columns.get_loc("open")] = first_open
    return df


def test_vwap_rsi_research_rsi2_defaults():
    p = _VrRsi2Reversion.default_params
    assert p["rsi2_profit_r"] == 0.5
    assert p["rsi2_exit"] == 70.0
    assert p["scale_out_half"] is True
    assert p["atr_stop_mult"] == 1.25
    assert p["min_stop_pct"] == 0.0035
    assert p["reward_risk"] == 1.5
    assert p["enable_short"] is True
    assert p["rsi2_short_entry"] == 95.0
    assert p["short_size_multiplier"] == 0.40


def test_vwap_rsi_research_rsi2_exit_gate_half_r_scale_out():
    pos = _VrPosition(symbol="TEST", qty=10, avg_entry_price=100.0,
                      market_price=101.0, strategy="rsi2_reversion",
                      stop_loss=98.0, initial_risk=2.0)
    # +1.0 = 0.5R and RSI 72 >= exit 70: bank half (default scale-out).
    sig = _VrRsi2Reversion().on_bar(
        _vr_ctx(position=pos), "TEST", _vr_rsi_frame(close=101.0, rsi2=72.0))
    assert sig is not None and sig.action == _VrSignalAction.SCALE_OUT_HALF
    # Just under 0.5R: hold. RSI under 70 at +1R: hold.
    assert _VrRsi2Reversion().on_bar(
        _vr_ctx(position=pos), "TEST",
        _vr_rsi_frame(close=100.9, rsi2=72.0)) is None
    assert _VrRsi2Reversion().on_bar(
        _vr_ctx(position=pos), "TEST",
        _vr_rsi_frame(close=102.0, rsi2=69.0)) is None
    # Short mirror: RSI <= 30 at +0.5R banks half.
    pos_s = _VrPosition(symbol="TEST", qty=-10, avg_entry_price=100.0,
                        market_price=99.0, strategy="rsi2_reversion",
                        stop_loss=102.0, initial_risk=2.0)
    sig_s = _VrRsi2Reversion().on_bar(
        _vr_ctx(position=pos_s), "TEST", _vr_rsi_frame(close=99.0, rsi2=28.0))
    assert sig_s is not None and sig_s.action == _VrSignalAction.SCALE_OUT_HALF


def test_vwap_rsi_research_rsi2_tighter_stop_and_target():
    sig = _VrRsi2Reversion().on_bar(_vr_ctx(), "TEST", _vr_rsi_frame())
    assert sig is not None and sig.action == _VrSignalAction.ENTER_LONG
    assert sig.stop_loss == _vr_pytest.approx(100.0 - 1.25)       # 1.25 ATR
    assert sig.take_profit == _vr_pytest.approx(100.0 + 1.5 * 1.25)
    assert sig.dynamic_size_multiplier == _vr_pytest.approx(1.0)
    # min_stop_pct floor 0.35% binds when ATR is tiny.
    sig2 = _VrRsi2Reversion().on_bar(
        _vr_ctx(), "TEST", _vr_rsi_frame(atr=0.05))
    assert sig2 is not None
    assert sig2.stop_loss == _vr_pytest.approx(100.0 - 0.35)


def test_vwap_rsi_research_rsi2_effective_atr_bar_range_capped():
    df = _vr_rsi_frame(atr=1.0)
    df.iloc[-1, df.columns.get_loc("high")] = 105.0   # 10-wide climax bar
    df.iloc[-1, df.columns.get_loc("low")] = 95.0
    df.iloc[-2, df.columns.get_loc("low")] = 94.0     # still stabilized
    sig = _VrRsi2Reversion().on_bar(_vr_ctx(), "TEST", df)
    assert sig is not None
    # effective_atr capped at 1.5x ATR: stop = 1.25 * 1.5, not 1.25 * 10.
    assert sig.stop_loss == _vr_pytest.approx(100.0 - 1.25 * 1.5)


def test_vwap_rsi_research_rsi2_structural_trend_at_1000_not_inverted():
    # 10:00 exactly, genuine uptrend morning: session open 99, EMA20
    # 100.5 > VWAP 99.95. Old inverted branch labelled this a downtrend
    # (session_open < EMA20) and blocked the dip-buy.
    df = _vr_rsi_frame(end="10:00", first_open=99.0)
    ctx = _vr_ctx(now=_vr_datetime(2026, 1, 6, 10, 0, tzinfo=_VR_ET))
    sig = _VrRsi2Reversion().on_bar(ctx, "TEST", df)
    assert sig is not None and sig.action == _VrSignalAction.ENTER_LONG


def test_vwap_rsi_research_rsi2_ema50_and_daily_sma20_derisk_not_ban():
    clean = _VrRsi2Reversion().on_bar(_vr_ctx(), "TEST", _vr_rsi_frame())
    # Below EMA50 (rising but above price): 0.60x, still trades.
    below_ema = _VrRsi2Reversion().on_bar(
        _vr_ctx(), "TEST", _vr_rsi_frame(ema50=(100.5, 101.5)))
    assert below_ema is not None
    assert below_ema.dynamic_size_multiplier == _vr_pytest.approx(0.60)
    assert below_ema.confidence < clean.confidence
    # Below daily SMA20: 0.70x. Both: 0.42x. Unknown SMA20: neutral.
    below_daily = _VrRsi2Reversion().on_bar(
        _vr_ctx(daily_sma20=110.0), "TEST", _vr_rsi_frame())
    assert below_daily.dynamic_size_multiplier == _vr_pytest.approx(0.70)
    both = _VrRsi2Reversion().on_bar(
        _vr_ctx(daily_sma20=110.0), "TEST", _vr_rsi_frame(ema50=(100.5, 101.5)))
    assert both.dynamic_size_multiplier == _vr_pytest.approx(0.42)
    above_daily = _VrRsi2Reversion().on_bar(
        _vr_ctx(daily_sma20=90.0), "TEST", _vr_rsi_frame())
    assert above_daily.dynamic_size_multiplier == _vr_pytest.approx(1.0)


def test_vwap_rsi_research_rsi2_short_probe_mirror_derisked():
    df = _vr_rsi_frame(rsi2=97.0, vwap=100.05, ema20=99.5,
                       ema50=(102.0, 101.0), red=True)
    sig = _VrRsi2Reversion().on_bar(_vr_ctx(), "TEST", df)
    assert sig is not None and sig.action == _VrSignalAction.ENTER_SHORT
    assert sig.dynamic_size_multiplier == _vr_pytest.approx(0.40)
    assert sig.stop_loss == _vr_pytest.approx(100.0 + 1.25)
    assert sig.take_profit == _vr_pytest.approx(100.0 - 1.5 * 1.25)
    # Above daily SMA20 fights drift: 0.40 * 0.70 floored to 0.30.
    sig2 = _VrRsi2Reversion().on_bar(_vr_ctx(daily_sma20=90.0), "TEST", df)
    assert sig2.dynamic_size_multiplier == _vr_pytest.approx(0.30)
    # Opt-out still honoured; below the 95 trigger no probe.
    assert _VrRsi2Reversion(params={"enable_short": False}).on_bar(
        _vr_ctx(), "TEST", df) is None
    df94 = _vr_rsi_frame(rsi2=94.0, vwap=100.05, ema20=99.5,
                         ema50=(102.0, 101.0), red=True)
    assert _VrRsi2Reversion().on_bar(_vr_ctx(), "TEST", df94) is None


# ---------------------------------------------------------------------------
# momentum / bear_momentum / news_breakout research upgrades (mbn)
# DB: momentum +$822, bear +$25, news +$1,819 PF1.28 (news shorts -$782);
# momentum-fade exits ~-$17k. Policy: derisk via dynamic_size_multiplier
# with a floor, never vetoes; EOD flatten unchanged.
# ---------------------------------------------------------------------------

import math as _mbn_math

from app.strategies.bear_momentum import BearMomentum as _MbnBear
from app.strategies.events import EventType as _MbnEventType
from app.strategies.events import MarketFacts as _MbnFacts
from app.strategies.momentum import MomentumCross as _MbnMomentum
from app.strategies.news_breakout import NewsBreakout as _MbnNews


def _mbn_ctx(position=None, now=None, **kw):
    return StrategyContext(
        position=position, equity=100_000.0, regime=Regime.TREND_UP,
        now=now or datetime(2026, 1, 6, 11, 0, tzinfo=ET), **kw)


def _mbn_frame(start="10:00", n=40, **cols):
    rows = {"open": [100.0] * n, "high": [100.6] * n, "low": [99.4] * n,
            "close": [100.0] * n, "volume": [50_000.0] * n,
            "ema9": [100.0] * n, "ema20": [100.0] * n, "vwap": [100.0] * n,
            "atr14": [0.5] * n, "vol_z": [1.0] * n, "macd_hist": [0.1] * n,
            "rsi14": [60.0] * n, "er20": [0.5] * n}
    rows.update(cols)
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} {start}", tz=ET),
                        periods=n, freq="1min")
    return pd.DataFrame(rows, index=idx)


def _mbn_set(df, col, value, pos=-1):
    df.iloc[pos, df.columns.get_loc(col)] = value
    return df


def _mbn_momentum_long_frame(start="10:00"):
    # close 100, bar range 1.2 > atr 0.5 -> effective_atr 1.2
    df = _mbn_frame(start=start, n=40, vwap=[99.0] * 40, ema20=[99.5] * 40,
                    ema9=[99.4] * 40)
    _mbn_set(df, "ema9", 99.8)
    _mbn_set(df, "open", 99.9)
    _mbn_set(df, "macd_hist", 0.2)
    return df


def _mbn_momentum_short_frame(rsi=40.0):
    df = _mbn_frame(vwap=[101.0] * 40, ema20=[100.5] * 40, ema9=[100.6] * 40,
                    macd_hist=[-0.1] * 40, rsi14=[rsi] * 40)
    _mbn_set(df, "ema9", 100.4)
    _mbn_set(df, "open", 100.1)
    _mbn_set(df, "macd_hist", -0.2)
    return df


def test_mbn_research_momentum_target_uses_same_risk_as_stop():
    sig = _MbnMomentum().on_bar(_mbn_ctx(), "TEST", _mbn_momentum_long_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    # stop risk = 2.0 * effective_atr(1.2) = 2.4; target = 2.5R of THAT
    assert sig.stop_loss == pytest.approx(97.6)
    assert sig.scale_out_target == pytest.approx(100.0 + 2.5 * 2.4)
    assert (sig.scale_out_target - 100.0) / (100.0 - sig.stop_loss) == pytest.approx(2.5)
    assert sig.dynamic_size_multiplier == pytest.approx(1.0)


def _mbn_momentum_fade_signal(entry_px, vwap):
    df = _mbn_frame(vwap=[vwap] * 40, ema20=[100.0] * 40, ema9=[100.1] * 40,
                    atr14=[1.0] * 40, high=[100.5] * 40, low=[99.5] * 40)
    _mbn_set(df, "ema9", 99.9)  # crossed_down
    pos = Position(symbol="TEST", qty=10, avg_entry_price=entry_px,
                   market_price=100.0, strategy="momentum",
                   stop_loss=entry_px - 5.0,
                   initial_qty=10,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    return _MbnMomentum().on_bar(_mbn_ctx(position=pos), "TEST", df)


def test_mbn_research_momentum_fade_exit_symmetric_in_vwap_state():
    # VWAP intact (close 100 >= 99.5 - 0.25): winner AND loser both held.
    # The old disposition-asymmetric guard cut the winner here.
    assert _mbn_momentum_fade_signal(entry_px=90.0, vwap=99.5) is None
    assert _mbn_momentum_fade_signal(entry_px=101.0, vwap=99.5) is None
    # VWAP lost (close 100 < 100.5 - 0.25): winner AND loser both exit.
    for entry in (90.0, 101.0):
        sig = _mbn_momentum_fade_signal(entry_px=entry, vwap=100.5)
        assert sig is not None and sig.action == SignalAction.EXIT


def test_mbn_research_momentum_spy_structural_stretch_derisk_not_veto():
    spy = _MbnMomentum().on_bar(
        _mbn_ctx(spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN),
        "TEST", _mbn_momentum_long_frame())
    assert spy is not None and spy.dynamic_size_multiplier == pytest.approx(0.50)

    df = _mbn_momentum_long_frame()
    df["ema20"] = 98.0  # structural downtrend (ema20 < vwap 99)
    _mbn_set(df, "ema9", 98.1, pos=-1)
    _mbn_set(df, "ema9", 97.9, pos=-2)
    structural = _MbnMomentum().on_bar(_mbn_ctx(), "TEST", df)
    assert structural is not None
    assert structural.dynamic_size_multiplier == pytest.approx(0.60)

    df2 = _mbn_momentum_long_frame()
    df2["vwap"] = 90.0  # stretched 10 / 1.2 = 8.3 ATR above VWAP
    df2["ema20"] = 95.0
    _mbn_set(df2, "ema9", 95.1, pos=-1)
    _mbn_set(df2, "ema9", 94.9, pos=-2)
    stretched = _MbnMomentum().on_bar(_mbn_ctx(), "TEST", df2)
    assert stretched is not None
    assert 0.30 <= stretched.dynamic_size_multiplier <= 0.40

    # Everything adverse at once still participates at the floor.
    df3 = _mbn_momentum_long_frame()
    df3["vwap"] = 90.0
    df3["ema20"] = 89.0  # structural down + stretched
    _mbn_set(df3, "ema9", 89.1, pos=-1)
    _mbn_set(df3, "ema9", 88.9, pos=-2)
    floored = _MbnMomentum().on_bar(
        _mbn_ctx(spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN),
        "TEST", df3)
    assert floored is not None
    assert floored.dynamic_size_multiplier == pytest.approx(0.30)


def test_mbn_research_momentum_short_rsi_floor_and_derisk_below_35():
    assert _MbnMomentum().on_bar(
        _mbn_ctx(), "TEST", _mbn_momentum_short_frame(rsi=20.0)) is None
    derisked = _MbnMomentum().on_bar(
        _mbn_ctx(), "TEST", _mbn_momentum_short_frame(rsi=32.0))
    assert derisked is not None and derisked.action == SignalAction.ENTER_SHORT
    assert derisked.dynamic_size_multiplier == pytest.approx(0.70)
    full = _MbnMomentum().on_bar(
        _mbn_ctx(), "TEST", _mbn_momentum_short_frame(rsi=40.0))
    assert full is not None and full.dynamic_size_multiplier == pytest.approx(1.0)
    # short target geometry also uses stop risk
    assert (100.0 - full.scale_out_target) / (full.stop_loss - 100.0) == pytest.approx(2.5)


def test_mbn_research_momentum_entry_delay_decoupled_from_incubation():
    df = _mbn_frame(start="09:06", n=30, vwap=[99.0] * 30, ema20=[99.5] * 30,
                    ema9=[99.4] * 30)  # last bar 09:35, 5m after open
    _mbn_set(df, "ema9", 99.8)
    _mbn_set(df, "open", 99.9)
    _mbn_set(df, "macd_hist", 0.2)
    now = datetime(2026, 1, 6, 9, 35, tzinfo=ET)
    assert _MbnMomentum.default_params["entry_delay_minutes"] == 15.0
    # Zero incubation no longer opens the entry gate (explicit 15m delay).
    assert _MbnMomentum(params={"incubation_minutes": 0.0}).on_bar(
        _mbn_ctx(now=now), "TEST", df) is None
    # Explicit zero delay enters despite a long incubation shield.
    sig = _MbnMomentum(params={"incubation_minutes": 60.0,
                               "entry_delay_minutes": 0.0}).on_bar(
        _mbn_ctx(now=now), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def _mbn_bear_frame(start="10:00", rsi=40.0, vol_z=1.0):
    df = _mbn_frame(start=start, vwap=[101.0] * 40, ema20=[100.5] * 40,
                    ema9=[100.6] * 40, macd_hist=[-0.1] * 40,
                    rsi14=[rsi] * 40, vol_z=[vol_z] * 40)
    _mbn_set(df, "ema9", 100.4)
    _mbn_set(df, "open", 100.1)
    _mbn_set(df, "macd_hist", -0.2)
    return df


def test_mbn_research_bear_signal_carries_target_and_trail():
    sig = _MbnBear().on_bar(_mbn_ctx(), "TEST", _mbn_bear_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT
    # stop = 100 + 2.5*1.2 = 103; target = 100 - 1.8*3.0 = 94.6
    assert sig.stop_loss == pytest.approx(103.0)
    assert sig.scale_out_target == pytest.approx(94.6)
    assert sig.trail_stop_dist == pytest.approx(1.2)
    assert sig.omit_take_profit is True
    assert sig.dynamic_size_multiplier == pytest.approx(1.0)


def test_mbn_research_bear_breakeven_scales_out_not_full_exit():
    strat = _MbnBear()
    pos = Position(symbol="TEST", qty=-10, avg_entry_price=100.0,
                   market_price=97.0, strategy="bear_momentum",
                   stop_loss=103.0, initial_qty=-10, initial_risk=2.0,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    df = _mbn_frame(close=[97.0] * 40, vwap=[98.0] * 40)
    sig = strat.on_bar(_mbn_ctx(position=pos), "TEST", df)  # +1.5R
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    assert "breakeven" in sig.reason.lower()
    # Return to entry afterwards: runner stop owns it, no full EXIT.
    df2 = _mbn_frame(close=[100.0] * 40, vwap=[100.0] * 40)
    pos.market_price = 100.0
    sig2 = strat.on_bar(_mbn_ctx(position=pos), "TEST", df2)
    assert sig2 is None or sig2.action != SignalAction.EXIT


def test_mbn_research_bear_afternoon_derisk_ramp():
    morning = _MbnBear().on_bar(_mbn_ctx(), "TEST", _mbn_bear_frame())
    assert morning.dynamic_size_multiplier == pytest.approx(1.0)
    # Frame ending 15:00: halfway down the 14:30->15:30 ramp.
    afternoon = _MbnBear().on_bar(
        _mbn_ctx(now=datetime(2026, 1, 6, 15, 0, tzinfo=ET)),
        "TEST", _mbn_bear_frame(start="14:21"))
    assert afternoon is not None
    assert afternoon.dynamic_size_multiplier == pytest.approx(0.65)
    # Frame ending 15:30: at the floor, still participating.
    late = _MbnBear().on_bar(
        _mbn_ctx(now=datetime(2026, 1, 6, 15, 30, tzinfo=ET)),
        "TEST", _mbn_bear_frame(start="14:51"))
    assert late is not None
    assert late.dynamic_size_multiplier == pytest.approx(0.30)


def test_mbn_research_bear_capitulation_is_derisked_probe():
    probe = _MbnBear().on_bar(
        _mbn_ctx(), "TEST", _mbn_bear_frame(rsi=25.0, vol_z=3.0))
    assert probe is not None and probe.action == SignalAction.ENTER_SHORT
    assert probe.dynamic_size_multiplier == pytest.approx(0.40)
    deep = _MbnBear().on_bar(
        _mbn_ctx(), "TEST", _mbn_bear_frame(rsi=20.0, vol_z=3.0))
    assert deep is not None
    assert deep.dynamic_size_multiplier == pytest.approx(0.30)
    # Low-volume oversold remains exhausted (no capitulation exception).
    assert _MbnBear().on_bar(
        _mbn_ctx(), "TEST", _mbn_bear_frame(rsi=25.0, vol_z=1.0)) is None


def test_mbn_research_bear_spy_bull_derisks_not_vetoes():
    sig = _MbnBear().on_bar(
        _mbn_ctx(spy_vwap_bias="above", spy_regime=Regime.TREND_UP),
        "TEST", _mbn_bear_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT
    assert sig.dynamic_size_multiplier == pytest.approx(0.50)
    weak = _MbnBear().on_bar(
        _mbn_ctx(spy_vwap_bias="above", spy_regime=Regime.TREND_UP,
                 rs_score=0.20),
        "TEST", _mbn_bear_frame())
    assert weak is not None
    assert weak.dynamic_size_multiplier == pytest.approx(1.0)


def _mbn_news_frame(short=False):
    n = 30  # 09:30 -> 09:59 RTH
    if not short:
        rows = {"open": [102.5] + [103.0] * 28 + [103.2],
                "high": [103.2] * 29 + [103.6],
                "low": [102.4] * 29 + [103.0],
                "close": [103.0] * 29 + [103.5],
                "volume": [1e5] * n, "vwap": [102.0] * n,
                "atr14": [1.0] * n, "vol_z": [3.5] * n}
    else:
        rows = {"open": [97.5] + [97.0] * 28 + [96.8],
                "high": [97.6] * 29 + [97.0],
                "low": [96.8] * 29 + [96.4],
                "close": [97.0] * 29 + [96.5],
                "volume": [1e5] * n, "vwap": [98.0] * n,
                "atr14": [1.0] * n, "vol_z": [3.5] * n}
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 09:30", tz=ET),
                        periods=n, freq="1min")
    return pd.DataFrame(rows, index=idx)


def _mbn_news_ctx(short=False, **kw):
    facts_kw = dict(distance_from_vwap_pct=1.5, distance_from_open_pct=1.0,
                    distance_from_orb_pct=1.0, volume_z=3.5,
                    gap_pct=-4.0 if short else 4.0, is_extended=False,
                    is_rejected=False, is_accepted=True)
    facts_kw.update(kw.pop("facts_kw", {}))
    return _mbn_ctx(event_type=_MbnEventType.SHOCK,
                    facts=_MbnFacts(**facts_kw), **kw)


def test_mbn_research_news_nan_guards_derisk_no_nan_geometry():
    df = _mbn_news_frame()
    _mbn_set(df, "atr14", float("nan"))
    _mbn_set(df, "high", 104.5)  # bar-range ATR fallback = 2.0
    _mbn_set(df, "low", 102.5)
    sig = _MbnNews().on_bar(_mbn_news_ctx(), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert _mbn_math.isfinite(sig.stop_loss)
    assert _mbn_math.isfinite(sig.scale_out_target)
    assert sig.dynamic_size_multiplier == pytest.approx(0.50)

    df2 = _mbn_news_frame()
    df2["vwap"] = float("nan")
    sig2 = _MbnNews().on_bar(_mbn_news_ctx(), "TEST", df2)
    assert sig2 is not None and _mbn_math.isfinite(sig2.stop_loss)
    assert sig2.dynamic_size_multiplier == pytest.approx(0.50)

    sig3 = _MbnNews().on_bar(
        _mbn_news_ctx(facts_kw={"gap_pct": float("nan"),
                                "distance_from_open_pct": 4.0}),
        "TEST", _mbn_news_frame())
    assert sig3 is not None and _mbn_math.isfinite(sig3.stop_loss)
    assert sig3.dynamic_size_multiplier == pytest.approx(0.50)

    # Unverifiable volume: fail safe, no entry.
    assert _MbnNews().on_bar(
        _mbn_news_ctx(facts_kw={"volume_z": float("nan")}),
        "TEST", _mbn_news_frame()) is None


def test_mbn_research_news_breakout_excludes_current_bar():
    df = _mbn_news_frame()
    df.iloc[0, df.columns.get_loc("high")] = 110.0  # session high far above
    df["high"] = [110.0] + [103.0] * 28 + [104.0]  # wide current bar
    # Close 103.5 breaks prior 15m high (103.0); including the current
    # bar's own 104.0 high in the reference would have blocked it.
    sig = _MbnNews().on_bar(_mbn_news_ctx(), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    # No break of prior extremes -> no entry.
    df2 = _mbn_news_frame()
    df2["high"] = [110.0] + [104.0] * 28 + [103.6]
    assert _MbnNews().on_bar(_mbn_news_ctx(), "TEST", df2) is None


def test_mbn_research_news_pmh_boost_only_recent_proximate_clear():
    recent = _MbnNews().on_bar(_mbn_news_ctx(pm_high=103.2),
                               "TEST", _mbn_news_frame())
    assert recent is not None and recent.confidence == pytest.approx(0.90)
    assert recent.scale_out_target == pytest.approx(103.5 + 3.25 * 1.25)
    assert "cleared PMH" in recent.reason

    stale_df = _mbn_news_frame()
    stale_df["close"] = [103.4] * 29 + [103.5]  # above PMH for >15 bars
    stale = _MbnNews().on_bar(_mbn_news_ctx(pm_high=103.2), "TEST", stale_df)
    assert stale is not None and stale.confidence == pytest.approx(0.85)
    assert stale.scale_out_target == pytest.approx(103.5 + 2.0 * 1.25)

    far = _MbnNews().on_bar(_mbn_news_ctx(pm_high=100.0),
                            "TEST", _mbn_news_frame())
    assert far is not None and far.confidence == pytest.approx(0.85)
    assert far.scale_out_target == pytest.approx(103.5 + 2.0 * 1.25)


def test_mbn_research_news_reset_clears_pending_state():
    strat = _MbnNews()
    strat._traded.add(("TEST", datetime(2026, 1, 6).date()))
    strat._vwap_fade_count["TEST"] = 2
    strat._pending_targets["TEST"] = 110.0
    strat._target_state["TEST"] = "pending"
    strat._entry_risk["TEST"] = 1.25
    strat._targets["TEST"] = 110.0
    strat.reset()
    assert strat._traded == set() and strat._vwap_fade_count == {}
    assert strat._pending_targets == {} and strat._target_state == {}
    assert strat._entry_risk == {} and strat._targets == {}


def test_mbn_research_news_short_derisk_and_earlier_scale_out():
    long_sig = _MbnNews().on_bar(_mbn_news_ctx(), "TEST", _mbn_news_frame())
    assert long_sig is not None
    assert long_sig.dynamic_size_multiplier == pytest.approx(1.0)
    assert long_sig.scale_out_target == pytest.approx(103.5 + 2.0 * 1.25)

    short_sig = _MbnNews().on_bar(_mbn_news_ctx(short=True), "TEST",
                                  _mbn_news_frame(short=True))
    assert short_sig is not None and short_sig.action == SignalAction.ENTER_SHORT
    assert short_sig.dynamic_size_multiplier == pytest.approx(0.60)
    # 1.5R earlier bank vs the long 2.0R (stop risk 1.25).
    assert short_sig.scale_out_target == pytest.approx(96.5 - 1.5 * 1.25)


def test_mbn_research_news_min_gap_vol_aligned_with_shock_gate():
    assert _MbnNews.default_params["min_gap_pct"] == 3.0
    assert _MbnNews.default_params["min_vol_z"] == 3.0
    # Below the SHOCK classifier floor (|gap|>3, vol_z>3): no entry even
    # though the old dead defaults (2.0/1.5) would have passed.
    assert _MbnNews().on_bar(
        _mbn_news_ctx(facts_kw={"gap_pct": 2.5}), "TEST",
        _mbn_news_frame()) is None
    assert _MbnNews().on_bar(
        _mbn_news_ctx(facts_kw={"volume_z": 2.5}), "TEST",
        _mbn_news_frame()) is None
    # Raising the params above SHOCK binds (tightens).
    assert _MbnNews(params={"min_gap_pct": 5.0}).on_bar(
        _mbn_news_ctx(), "TEST", _mbn_news_frame()) is None
    assert _MbnNews(params={"min_vol_z": 4.0}).on_bar(
        _mbn_news_ctx(), "TEST", _mbn_news_frame()) is None


# ===========================================================================
# Relative-strength research upgrades (2026-12-11)
# RS was -$839 in the DB (longs -$1,283, shorts +$444): the RELATIVE_LAG
# event gate (sign-only vs VWAP) barely intersected the strategy's
# near-reclaim requirement, EXPANSION precedence starved it on breakout
# bars, volume was a cliff, confidence was flat 0.8, stops ignored any
# atr_stop_mult param, and the pipeline penalized the VWAP misalignment
# that defines the setup. These tests pin the graded/derisk fixes.
# ===========================================================================

from datetime import timedelta as _rs_timedelta

import app.strategies as _rs_strategies_pkg  # noqa: F401  registers all
from app.core.domain import Signal as _RsSignal
from app.strategies.events import detect_event_and_facts as _rs_detect
from app.strategies.pipeline import SignalPipeline as _RsPipeline
from app.strategies.relative_strength import RelativeStrength as _RsStrat

_RS_NOW = datetime(2026, 1, 6, 11, 0, tzinfo=ET)


def _rs_research_frame(close=101.0, vwap=100.5, atr=1.0, vol_z=2.0,
                       prior_high=100.5, prior_low=99.5, start=f"{DAY} 10:21"):
    """40 bars ending 11:00 ET; prior highs/lows frame the local range."""
    n = 40
    idx = pd.date_range(start=pd.Timestamp(start, tz=ET), periods=n, freq="1min")
    return pd.DataFrame({
        "open": [100.0] * (n - 1) + [close - 0.2],
        "high": [prior_high] * (n - 1) + [max(prior_high, close + 0.1)],
        "low": [prior_low] * (n - 1) + [min(prior_low, close - 0.1)],
        "close": [100.0] * (n - 1) + [close],
        "volume": [50_000.0] * n,
        "vwap": [vwap] * n,
        "atr14": [atr] * n,
        "vol_z": [vol_z] * n,
    }, index=idx)


def _rs_research_ctx(rs=0.9, vol_z=2.0, position=None, now=_RS_NOW,
                     event_type=EventType.RELATIVE_LAG, facts="default"):
    if facts == "default":
        facts = MarketFacts(
            distance_from_vwap_pct=0.5, distance_from_open_pct=1.0,
            distance_from_orb_pct=0.5, volume_z=vol_z, gap_pct=0.0,
            is_extended=False, is_rejected=False, is_accepted=True)
    return StrategyContext(
        position=position, equity=100_000.0, regime=Regime.TREND_UP,
        now=now, event_type=event_type, facts=facts, rs_score=rs)


def _rs_research_long(params=None, rs=0.9, vol_z=2.0, **frame_kw):
    return _RsStrat(params=params).on_bar(
        _rs_research_ctx(rs=rs, vol_z=vol_z), "TEST",
        _rs_research_frame(vol_z=vol_z, **frame_kw))


def _rs_research_short(params=None, rs=0.1, vol_z=2.0, **frame_kw):
    frame_kw.setdefault("close", 99.0)
    frame_kw.setdefault("vwap", 99.5)  # dist -0.5 ATR: VWAP just lost
    return _RsStrat(params=params).on_bar(
        _rs_research_ctx(rs=rs, vol_z=vol_z), "TEST",
        _rs_research_frame(vol_z=vol_z, **frame_kw))


def _rs_research_event_frame(close=101.0, open_px=100.6, high=101.1,
                             low=100.5, vwap=100.5, vol_z=1.0,
                             prior_high=100.5, prior_low=99.5):
    """20 RTH bars; last bar is an accepted ORB expansion by default."""
    n = 20
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 09:30", tz=ET),
                        periods=n, freq="1min")
    return pd.DataFrame({
        "open": [100.0] * (n - 1) + [open_px],
        "high": [prior_high] * (n - 1) + [high],
        "low": [prior_low] * (n - 1) + [low],
        "close": [100.0] * (n - 1) + [close],
        "volume": [50_000.0] * n,
        "vwap": [vwap] * n,
        "atr14": [1.0] * n,
        "vol_z": [vol_z] * n,
    }, index=idx)


def test_rs_research_event_reclaim_long_preempts_expansion():
    # Reclaim variant: rs extreme, close +0.5 ATR above VWAP, accepted
    # ORB breakout -- previously EXPANSION (ORB) starved RS here.
    event, _ = _rs_detect("TEST", _rs_research_event_frame(), rs_score=0.9)
    assert event == EventType.RELATIVE_LAG


def test_rs_research_event_moderate_lag_yields_to_expansion():
    # rs 0.82 is a lag but below RS's long trading extreme (0.85):
    # ORB keeps the expansion bar.
    event, _ = _rs_detect("TEST", _rs_research_event_frame(), rs_score=0.82)
    assert event == EventType.EXPANSION
    # No rs at all: expansion unchanged (other strategies not broken).
    event, _ = _rs_detect("TEST", _rs_research_event_frame())
    assert event == EventType.EXPANSION


def test_rs_research_event_beyond_reclaim_cap_is_expansion():
    # +3 ATR above VWAP is extended, not a reclaim: no lag claim.
    event, _ = _rs_detect("TEST", _rs_research_event_frame(vwap=98.0),
                          rs_score=0.9)
    assert event == EventType.EXPANSION


def test_rs_research_event_classic_lag_and_short_vwap_loss():
    # Classic long lag: -0.3 ATR below VWAP, inside the opening range.
    df = _rs_research_event_frame(close=100.2, open_px=100.0, high=100.3,
                                  low=99.9, vwap=100.5)
    event, _ = _rs_detect("TEST", df, rs_score=0.9)
    assert event == EventType.RELATIVE_LAG
    # Short mirror: weak rs, close -0.3 ATR below VWAP (VWAP just lost)
    # was previously unclassifiable (short lag required dist > 0).
    df = _rs_research_event_frame(close=99.8, open_px=100.0, high=100.1,
                                  low=99.7, vwap=100.1)
    event, _ = _rs_detect("TEST", df, rs_score=0.1)
    assert event == EventType.RELATIVE_LAG


def test_rs_research_event_deep_lag_not_classified():
    # -2 ATR below VWAP is a falling lag, outside the reclaim band.
    df = _rs_research_event_frame(close=98.0, open_px=98.05, high=98.1,
                                  low=97.9, vwap=100.0)
    event, _ = _rs_detect("TEST", df, rs_score=0.9)
    assert event == EventType.NONE


def test_rs_research_reclaim_event_feeds_strategy_entry():
    df = _rs_research_frame()  # close 101, vwap 100.5, vol_z 2
    event, facts = _rs_detect("TEST", df, rs_score=0.9)
    assert event == EventType.RELATIVE_LAG
    sig = _RsStrat().on_bar(
        _rs_research_ctx(rs=0.9, event_type=event, facts=facts), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert "reclaim" in sig.reason


def test_rs_research_stop_mult_defaults_and_reward_risk():
    sig = _rs_research_long()  # close 101, atr 1, long mult 1.25, rr 2.5
    assert sig.stop_loss == pytest.approx(101.0 - 1.25)
    assert sig.take_profit == pytest.approx(101.0 + 1.25 * 2.5)
    sig = _rs_research_short()  # close 99, short mult 1.5
    assert sig.stop_loss == pytest.approx(99.0 + 1.5)
    assert sig.take_profit == pytest.approx(99.0 - 1.5 * 2.5)
    sig = _rs_research_long(params={"reward_risk": 2.0})
    assert sig.take_profit == pytest.approx(101.0 + 1.25 * 2.0)


def test_rs_research_atr_stop_mult_param_used_and_side_override_wins():
    sig = _rs_research_long(params={"atr_stop_mult": 2.0})
    assert sig.stop_loss == pytest.approx(99.0)
    assert sig.take_profit == pytest.approx(101.0 + 2.0 * 2.5)
    sig = _rs_research_long(params={"atr_stop_mult": 2.0,
                                    "long_atr_stop_mult": 1.0})
    assert sig.stop_loss == pytest.approx(100.0)
    sig = _rs_research_short(params={"short_atr_stop_mult": 2.0})
    assert sig.stop_loss == pytest.approx(101.0)


def test_rs_research_confidence_graded_and_long_base_lower():
    weak = _rs_research_long(rs=0.86, vol_z=1.5)
    strong = _rs_research_long(rs=0.99, vol_z=3.0)
    assert strong.confidence > weak.confidence
    long_sig = _rs_research_long(rs=0.9, vol_z=2.0)
    short_sig = _rs_research_short(rs=0.1, vol_z=2.0)
    # Symmetric extremity/volume: profitable short side starts higher.
    assert short_sig.confidence > long_sig.confidence
    assert 0.45 <= weak.confidence <= 0.92


def test_rs_research_vol_cliff_becomes_derisk_curve():
    low = _rs_research_long(vol_z=0.2)
    assert low is not None  # no veto: emits, sized down
    assert low.dynamic_size_multiplier == pytest.approx(
        0.30 + 0.70 * (0.2 / 1.5), abs=1e-3)
    full = _rs_research_long(vol_z=2.0)
    assert full.dynamic_size_multiplier == pytest.approx(1.0)
    assert low.confidence < full.confidence


def test_rs_research_short_vol_z_min_param():
    # Same vol_z: short target (1.0) derisks less than long target (1.5).
    short_sig = _rs_research_short(vol_z=0.5)
    long_sig = _rs_research_long(vol_z=0.5)
    assert short_sig.dynamic_size_multiplier > long_sig.dynamic_size_multiplier
    # Raising short_vol_z_min tightens the short curve.
    strict = _rs_research_short(params={"short_vol_z_min": 2.0}, vol_z=0.5)
    assert strict.dynamic_size_multiplier < short_sig.dynamic_size_multiplier


def test_rs_research_symmetric_vwap_cap_derisks_beyond_cap():
    # dist +2 ATR (cap 1.0): excess 1 ATR -> 0.75x, both sides mirror.
    long_sig = _rs_research_long(close=102.0, vwap=100.0)
    short_sig = _rs_research_short(close=98.0, vwap=100.0)
    assert long_sig.dynamic_size_multiplier == pytest.approx(0.75)
    assert short_sig.dynamic_size_multiplier == pytest.approx(0.75)


def test_rs_research_vwap_tolerance_band_symmetric():
    # Long still 0.6 ATR below VWAP (deep lag): no reclaim, no entry.
    assert _rs_research_long(close=99.4, vwap=100.0, prior_high=99.0) is None
    # Short still 0.6 ATR above VWAP (VWAP not lost): mirror, no entry.
    assert _rs_research_short(close=100.6, vwap=100.0, prior_low=101.0,
                              prior_high=101.5) is None


class _RsResearchModel:
    def score_action(self, features, action):
        return 1.0


def _rs_research_pipeline_score(strategy, px, vwap=100.0):
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 10:55", tz=ET),
                        periods=5, freq="1min")
    df = pd.DataFrame({"open": [px] * 5, "high": [px] * 5, "low": [px] * 5,
                       "close": [px] * 5, "volume": [50_000.0] * 5,
                       "vwap": [vwap] * 5, "vol_z": [0.0] * 5}, index=idx)
    sig = _RsSignal(symbol="TEST", action=SignalAction.ENTER_LONG,
                    confidence=0.8, strategy=strategy, reason="t", price=px,
                    stop_loss=px - 2.0, take_profit=px + 5.0)
    pipe = _RsPipeline(_RsResearchModel(), ml_threshold=0.0)
    accepted, _ = pipe.process("TEST", df, [sig], Regime.RANGE,
                               features=pd.Series(dtype=float))
    assert accepted
    return accepted[0].score


def test_rs_research_pipeline_alignment_strategy_aware():
    # RS long below VWAP (its defining lag) is neutral; reclaim above
    # earns only the modest 1.05 bonus.
    rs_mis = _rs_research_pipeline_score("relative_strength", 99.0)
    rs_ali = _rs_research_pipeline_score("relative_strength", 101.0)
    assert rs_mis / rs_ali == pytest.approx(1.0 / 1.05, rel=1e-3)
    # Generic breakout strategy keeps 0.8 / 1.1.
    orb_mis = _rs_research_pipeline_score("orb", 99.0)
    orb_ali = _rs_research_pipeline_score("orb", 101.0)
    assert orb_mis / orb_ali == pytest.approx(0.8 / 1.1, rel=1e-3)
    # vwap_reversion remains fully neutral.
    vr_mis = _rs_research_pipeline_score("vwap_reversion", 99.0)
    vr_ali = _rs_research_pipeline_score("vwap_reversion", 101.0)
    assert vr_mis == pytest.approx(vr_ali)


def _rs_research_position(qty=10.0, opened_minutes_ago=30.0):
    return Position(symbol="TEST", qty=qty, avg_entry_price=100.0,
                    market_price=101.0, strategy="relative_strength",
                    opened_at=_RS_NOW - _rs_timedelta(minutes=opened_minutes_ago))


def test_rs_research_decay_scale_out_long_once_after_min_hold():
    strat = _RsStrat()
    ctx = _rs_research_ctx(rs=0.45, position=_rs_research_position(),
                           event_type=None, facts=None)
    sig = strat.on_bar(ctx, "TEST", _rs_research_frame())
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    # Once only: the runner is left to SL/TP/EOD.
    assert strat.on_bar(ctx, "TEST", _rs_research_frame()) is None


def test_rs_research_decay_scale_out_guards():
    frame = _rs_research_frame()
    # Before min hold: no scale-out.
    ctx = _rs_research_ctx(rs=0.45, event_type=None, facts=None,
                           position=_rs_research_position(opened_minutes_ago=5))
    assert _RsStrat().on_bar(ctx, "TEST", frame) is None
    # RS still strong: thesis intact.
    ctx = _rs_research_ctx(rs=0.7, event_type=None, facts=None,
                           position=_rs_research_position())
    assert _RsStrat().on_bar(ctx, "TEST", frame) is None
    # rs unavailable in ctx (symbol outside scanner pool): skip, no crash.
    ctx = _rs_research_ctx(rs=None, event_type=None, facts=None,
                           position=_rs_research_position())
    assert _RsStrat().on_bar(ctx, "TEST", frame) is None


def test_rs_research_decay_scale_out_short_mirror_and_eod_wins():
    ctx = _rs_research_ctx(rs=0.55, event_type=None, facts=None,
                           position=_rs_research_position(qty=-10.0))
    sig = _RsStrat().on_bar(ctx, "TEST", _rs_research_frame())
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    # EOD flatten takes precedence over the decay scale-out.
    eod_frame = _rs_research_frame(start=f"{DAY} 15:16")  # last bar 15:55
    ctx = _rs_research_ctx(rs=0.45, event_type=None, facts=None,
                           position=_rs_research_position(),
                           now=datetime(2026, 1, 6, 15, 55, tzinfo=ET))
    sig = _RsStrat().on_bar(ctx, "TEST", eod_frame)
    assert sig is not None and sig.action == SignalAction.EXIT


def test_rs_research_stop_mult_full_dict_db_params():
    # Full-dict save: side at default + customized atr_stop_mult -> atr wins;
    # customized side + customized atr -> side (specific) wins.
    sig = _rs_research_long(params={"atr_stop_mult": 2.0,
                                    "long_atr_stop_mult": 1.25,
                                    "short_atr_stop_mult": 1.5})
    assert sig.stop_loss == pytest.approx(99.0)
    sig = _rs_research_long(params={"atr_stop_mult": 1.5,
                                    "long_atr_stop_mult": 1.25})
    assert sig.stop_loss == pytest.approx(101.0 - 1.25)


def test_tunable_params_exist_in_default_params():
    """Shadow tuning a param the strategy doesn't have is a silent no-op."""
    from app.core.participation import TUNABLE_PARAMS
    from app.strategies.base import create_strategies

    by_name = {s.name: s for s in create_strategies()}
    for strat, params in TUNABLE_PARAMS.items():
        assert strat in by_name, strat
        missing = set(params) - set(by_name[strat].default_params)
        assert not missing, f"{strat}: tunables not in default_params: {missing}"
