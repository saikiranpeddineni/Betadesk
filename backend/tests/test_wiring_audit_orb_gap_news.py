"""Wiring audit regressions: orb / gap_and_go / news_breakout live path.

Covers defects found 2026-12-12: NaN telemetry grading as maximum
confidence/size, fade counts erased by missing VWAP/ATR, ORB scale-out
before EOD + burned on engine suppression + chop target from ratcheted
stop + misattributed R, news position management gated on classifier
facts (zero-signal Dec 11 session), uncapped stop geometry vs the risk
2.5% cap, dead max_ext range in gap location check, tz-naive frames
crashing on_bar, and unbounded preset/DB params for all three.
"""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.core.domain import Position, Regime, SignalAction
from app.strategies.base import StrategyContext
from app.strategies.events import EventType, MarketFacts
from app.strategies.gap_and_go import GapAndGo
from app.strategies.news_breakout import NewsBreakout
from app.strategies.orb import OpeningRangeBreakout

ET = ZoneInfo("America/New_York")
DAY = "2026-01-06"
NAN = float("nan")


def _ctx(position=None, regime=Regime.TREND_UP, **kw):
    kw.setdefault("now", datetime(2026, 1, 6, 11, 0, tzinfo=ET))
    return StrategyContext(position=position, equity=100_000.0,
                           regime=regime, **kw)


def _frame(start="10:00", n=5, close=101.0, vwap=100.0, atr=1.0, **cols):
    rows = {"open": [close] * n, "high": [close + 0.2] * n,
            "low": [close - 0.2] * n, "close": [close] * n,
            "volume": [1e5] * n, "vwap": [vwap] * n, "atr14": [atr] * n,
            "vol_z": [1.0] * n, "ema9": [close] * n, "ema20": [close] * n}
    rows.update(cols)
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} {start}", tz=ET),
                        periods=n, freq="1min")
    return pd.DataFrame(rows, index=idx)


def _pos(strategy, close=101.0, qty=10, entry=100.0, **kw):
    kw.setdefault("initial_qty", qty)
    kw.setdefault("opened_at", datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    return Position(symbol="TEST", qty=qty, avg_entry_price=entry,
                    market_price=close, strategy=strategy, **kw)


def _facts(**kw):
    base = dict(distance_from_vwap_pct=1.0, distance_from_open_pct=1.0,
                distance_from_orb_pct=1.0, volume_z=3.5, gap_pct=4.0,
                is_extended=False, is_rejected=False, is_accepted=True)
    base.update(kw)
    return MarketFacts(**base)


# --- ORB: NaN evidence must not grade as maximum ---------------------------

def test_orb_nan_vol_rs_grade_as_no_evidence():
    assert OpeningRangeBreakout._graded_confidence(NAN, True, NAN, True) == \
        pytest.approx(0.65)  # 0.55 + acceptance only, not 0.95
    strat = OpeningRangeBreakout()
    assert strat._long_size_multiplier(NAN, True, NAN) == pytest.approx(0.75)
    assert strat._long_size_multiplier(NAN, False, None) == pytest.approx(0.55)


def test_orb_vol_z_nan_falls_back_to_frame():
    df = _frame(vol_z=[2.5] * 5)
    ctx = _ctx(facts=_facts(volume_z=NAN))
    assert OpeningRangeBreakout._vol_z(ctx, df) == pytest.approx(2.5)
    ctx2 = _ctx(facts=_facts(volume_z=None))
    assert OpeningRangeBreakout._vol_z(ctx2, df) == pytest.approx(2.5)


# --- ORB: position management ----------------------------------------------

def test_orb_eod_exit_beats_scale_out():
    strat = OpeningRangeBreakout()
    strat._set_target("TEST", 102.0, risk=2.0)
    sig = strat.on_bar(_ctx(position=_pos("orb", 103.0, stop_loss=98.0)),
                       "TEST", _frame(start="15:51", close=103.0))
    assert sig is not None and sig.action == SignalAction.EXIT
    assert "End of day" in sig.reason


def test_orb_scale_out_reason_reports_actual_r():
    strat = OpeningRangeBreakout()
    strat._set_target("TEST", 105.0, risk=2.0)  # 2.5R, not "2R"
    sig = strat.on_bar(_ctx(position=_pos("orb", 105.5, stop_loss=98.0)),
                       "TEST", _frame(close=105.5))
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    assert "2.50R" in sig.reason


def test_orb_scale_out_retries_next_bar_if_not_reduced():
    strat = OpeningRangeBreakout()
    strat._set_target("TEST", 102.0, risk=2.0)
    pos = _pos("orb", 102.5, stop_loss=98.0)
    df = _frame(close=102.5)
    assert strat.on_bar(_ctx(position=pos), "TEST", df) is not None
    # Same bar: no duplicate emission.
    assert strat.on_bar(_ctx(position=pos), "TEST", df) is None
    # Next bar, qty unreduced (engine suppressed/rejected): retry.
    df2 = _frame(start="10:05", close=102.5)
    sig = strat.on_bar(_ctx(position=pos), "TEST", df2)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    # Once reduced, never re-bank.
    pos2 = _pos("orb", 102.5, qty=5, stop_loss=98.0, initial_qty=10)
    df3 = _frame(start="10:10", close=102.5)
    assert strat.on_bar(_ctx(position=pos2), "TEST", df3) is None


def test_orb_scale_out_not_emitted_for_single_share():
    strat = OpeningRangeBreakout()
    strat._set_target("TEST", 102.0, risk=2.0)
    pos = _pos("orb", 102.5, qty=1, stop_loss=98.0)
    assert strat.on_bar(_ctx(position=pos), "TEST",
                        _frame(close=102.5)) is None


def test_orb_chop_target_uses_entry_risk_not_ratcheted_stop():
    # Stop ratcheted to 99.9 (risk 0.1): chop target must stay at
    # entry + 0.75 * initial_risk(2.0) = 101.5, not 100.075.
    pos = _pos("orb", 100.2, stop_loss=99.9, initial_risk=2.0)
    sig = OpeningRangeBreakout().on_bar(
        _ctx(position=pos, regime=Regime.RANGE), "TEST",
        _frame(close=100.2))
    assert sig is None


def test_orb_fade_count_survives_nan_vwap_bar():
    strat = OpeningRangeBreakout()
    pos = _pos("orb", 98.0, stop_loss=95.0)
    ctx = _ctx(position=pos)
    assert strat.on_bar(ctx, "TEST", _frame(close=98.0, vwap=100.0)) is None
    assert strat._vwap_fade_count["TEST"] == 1
    # NaN VWAP: hold, do not reset confirmed fade evidence.
    assert strat.on_bar(ctx, "TEST", _frame(close=98.0, vwap=NAN)) is None
    assert strat._vwap_fade_count["TEST"] == 1
    # Missing VWAP column: same.
    df = _frame(close=98.0).drop(columns=["vwap"])
    assert strat.on_bar(ctx, "TEST", df) is None
    assert strat._vwap_fade_count["TEST"] == 1
    sig = strat.on_bar(ctx, "TEST", _frame(start="10:01", close=98.0, vwap=100.0))
    assert sig is not None and sig.action == SignalAction.EXIT


def test_orb_nan_close_eod_price_fallback():
    pos = _pos("orb", 101.0, stop_loss=98.0)
    sig = OpeningRangeBreakout().on_bar(
        _ctx(position=pos), "TEST", _frame(start="15:51", close=NAN))
    assert sig is not None and sig.action == SignalAction.EXIT
    assert math.isfinite(sig.price)


# --- Gap -------------------------------------------------------------------

def _gap_frame(atr=1.0, close=103.5, ema20=103.0, vwap=103.0, gap_pct=3.0):
    day_open = 100.0 * (1 + gap_pct / 100.0)
    prev_idx = pd.date_range(start=pd.Timestamp("2026-01-05 15:57", tz=ET),
                             periods=3, freq="1min")
    prev = pd.DataFrame(
        {"open": [100.0] * 3, "high": [100.5] * 3, "low": [99.5] * 3,
         "close": [100.0] * 3, "volume": [1e5] * 3, "ema9": [100.0] * 3,
         "ema20": [100.0] * 3, "vwap": [100.0] * 3, "vol_z": [0.0] * 3,
         "atr14": [atr] * 3}, index=prev_idx)
    n = 11
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 09:30", tz=ET),
                        periods=n, freq="1min")
    rth = pd.DataFrame(
        {"open": [day_open] + [close - 0.3] * (n - 1),
         "high": [close + 0.1] * n, "low": [close - 0.7] * n,
         "close": [close - 0.3] * (n - 1) + [close],
         "volume": [1e5] * n, "ema9": [close - 0.3] * n,
         "ema20": [ema20] * n, "vwap": [vwap] * n,
         "vol_z": [2.0] * n, "atr14": [atr] * n}, index=idx)
    return pd.concat([prev, rth])


def _gap_ctx(**kw):
    kw.setdefault("spy_vwap_bias", "above")
    kw.setdefault("spy_regime", Regime.TREND_UP)
    kw.setdefault("mover_change_pct", 0.5)
    return _ctx(**kw)


def test_gap_wide_atr_stop_capped_and_geometry_consistent():
    # ATR 4 on a 103.5 stock: raw stop distance 6.0 (5.8%). Cap 2.5%.
    sig = GapAndGo().on_bar(_gap_ctx(), "TEST",
                            _gap_frame(atr=4.0, ema20=95.0, vwap=102.0))
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    risk = sig.price - sig.stop_loss
    assert risk == pytest.approx(sig.price * 0.025, abs=0.01)
    assert sig.trail_stop_dist == pytest.approx(risk, abs=0.01)
    assert (sig.scale_out_target - sig.price) / risk == pytest.approx(2.5, abs=0.01)
    assert sig.dynamic_size_multiplier <= 0.5  # capped-stop derisk


def test_gap_max_ext_param_reaches_location_check():
    # Extension 4 ATR: default max_ext 4.5 must allow (location check
    # used to hardcode 3.5, making the param range above 3.5 dead).
    df = _gap_frame(atr=1.0, close=107.0, ema20=106.0, vwap=103.0,
                    gap_pct=3.0)
    sig = GapAndGo().on_bar(_gap_ctx(), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    # Tightening the param still binds.
    assert GapAndGo(params={"max_ext_vwap_atr": 3.0}).on_bar(
        _gap_ctx(), "TEST", df) is None


def test_gap_nan_facts_gap_falls_back_to_proxy():
    # No prior session in frame + NaN facts gap: mover proxy, derisked,
    # instead of starving on NaN comparisons.
    df = _gap_frame().iloc[3:]  # today only
    ctx = _gap_ctx(mover_change_pct=3.5, facts=_facts(gap_pct=NAN))
    sig = GapAndGo().on_bar(ctx, "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert sig.dynamic_size_multiplier < 1.0


def test_gap_inf_atr_rejected():
    assert GapAndGo().on_bar(_gap_ctx(), "TEST",
                             _gap_frame(atr=float("inf"))) is None


def test_gap_eod_nan_close_price_fallback():
    pos = _pos("gap_and_go", 101.0)
    sig = GapAndGo().on_bar(_ctx(position=pos), "TEST",
                            _frame(start="15:51", close=NAN))
    assert sig is not None and sig.action == SignalAction.EXIT
    assert math.isfinite(sig.price)


# --- News ------------------------------------------------------------------

def _news_frame(short=False, atr=1.0):
    n = 30
    if not short:
        rows = {"open": [102.5] + [103.0] * 28 + [103.2],
                "high": [103.2] * 29 + [103.6],
                "low": [102.4] * 29 + [103.0],
                "close": [103.0] * 29 + [103.5],
                "volume": [1e5] * n, "vwap": [102.0] * n,
                "atr14": [atr] * n, "vol_z": [3.5] * n}
    else:
        rows = {"open": [97.5] + [97.0] * 28 + [96.8],
                "high": [97.6] * 29 + [97.0],
                "low": [96.8] * 29 + [96.4],
                "close": [97.0] * 29 + [96.5],
                "volume": [1e5] * n, "vwap": [98.0] * n,
                "atr14": [atr] * n, "vol_z": [3.5] * n}
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 09:30", tz=ET),
                        periods=n, freq="1min")
    return pd.DataFrame(rows, index=idx)


def _news_ctx(short=False, event=EventType.SHOCK, **kw):
    kw.setdefault("facts", _facts(gap_pct=-4.0 if short else 4.0))
    return _ctx(event_type=event, **kw)


def test_news_position_managed_without_classifier_facts():
    pos = _pos("news_breakout", 101.0)
    sig = NewsBreakout().on_bar(_ctx(position=pos), "TEST",
                                _frame(start="15:51", close=101.0))
    assert sig is not None and sig.action == SignalAction.EXIT
    assert "End of day" in sig.reason


def test_news_fade_count_survives_missing_telemetry():
    strat = NewsBreakout()
    pos = _pos("news_breakout", 98.0)
    ctx = _news_ctx(position=pos)
    df = _frame(close=98.0, vwap=100.0)
    for _ in range(2):
        assert strat.on_bar(ctx, "TEST", df) is None
    assert strat._vwap_fade_count["TEST"] == 2
    assert strat.on_bar(ctx, "TEST",
                        _frame(close=98.0, vwap=NAN)) is None
    assert strat._vwap_fade_count["TEST"] == 2  # not reset
    sig = strat.on_bar(ctx, "TEST", df)
    assert sig is not None and sig.action == SignalAction.EXIT


def test_news_naive_opened_at_does_not_crash():
    pos = _pos("news_breakout", 98.0,
               opened_at=datetime(2026, 1, 6, 10, 0))  # naive
    sig = NewsBreakout().on_bar(_news_ctx(position=pos), "TEST",
                                _frame(close=98.0, vwap=100.0))
    assert sig is None  # fade bar 1 of 3, no crash


def test_news_probe_tier_participates_derisked():
    # Dec 11 zero-signal wiring: non-SHOCK bar, gap 2.5 / vol 2.5.
    ctx = _news_ctx(event=EventType.EXPANSION,
                    facts=_facts(gap_pct=2.5, volume_z=2.5))
    sig = NewsBreakout().on_bar(ctx, "TEST", _news_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert sig.dynamic_size_multiplier == pytest.approx(0.30)
    assert sig.confidence <= 0.65
    assert "probe" in sig.reason
    # Below probe floor: still no entry.
    ctx2 = _news_ctx(event=EventType.EXPANSION,
                     facts=_facts(gap_pct=1.5, volume_z=2.5))
    assert NewsBreakout().on_bar(ctx2, "TEST", _news_frame()) is None
    # REVERSAL bars never probe.
    ctx3 = _news_ctx(event=EventType.REVERSAL,
                     facts=_facts(gap_pct=2.5, volume_z=2.5))
    assert NewsBreakout().on_bar(ctx3, "TEST", _news_frame()) is None
    # SHOCK tier unchanged: full size, full confidence.
    sig4 = NewsBreakout().on_bar(_news_ctx(), "TEST", _news_frame())
    assert sig4 is not None
    assert sig4.dynamic_size_multiplier == pytest.approx(1.0)
    assert sig4.confidence == pytest.approx(0.85)


def test_news_wide_atr_stop_capped():
    sig = NewsBreakout().on_bar(_news_ctx(), "TEST", _news_frame(atr=4.0))
    assert sig is not None
    risk = sig.price - sig.stop_loss
    assert risk == pytest.approx(sig.price * 0.025, abs=0.01)
    assert sig.stop_loss > 0
    assert sig.dynamic_size_multiplier <= 0.5


def test_news_missing_vwap_column_derisks_like_nan():
    df = _news_frame().drop(columns=["vwap"])
    sig = NewsBreakout().on_bar(_news_ctx(), "TEST", df)
    assert sig is not None
    assert sig.dynamic_size_multiplier == pytest.approx(0.50)


# --- Shared: tz-naive frames + param clamps --------------------------------

@pytest.mark.parametrize("cls", [OpeningRangeBreakout, GapAndGo, NewsBreakout])
def test_tz_naive_frame_does_not_crash(cls):
    df = _frame()
    df.index = df.index.tz_localize(None)
    ctx = _ctx(event_type=EventType.SHOCK, facts=_facts())
    assert cls().on_bar(ctx, "TEST", df) is None  # no crash, no signal


def test_param_clamps_bound_absurd_payloads():
    orb = OpeningRangeBreakout(params={
        "atr_stop_mult": -5.0, "reward_risk": 99.0, "min_vol_z": -3.0,
        "long_base_size_multiplier": 5.0, "long_confirmation": "yes"})
    assert orb.params["atr_stop_mult"] == pytest.approx(0.25)
    assert orb.params["reward_risk"] == pytest.approx(4.0)
    assert orb.params["min_vol_z"] == pytest.approx(0.0)
    assert orb.params["long_base_size_multiplier"] == pytest.approx(1.0)
    assert orb.params["long_confirmation"] is True

    gap = GapAndGo(params={"stop_atr_mult": -1.0, "reward_risk": 99.0,
                           "time_decay_floor": 5.0, "max_stop_pct": 50.0})
    assert gap.params["stop_atr_mult"] == pytest.approx(0.25)
    assert gap.params["reward_risk"] == pytest.approx(4.0)
    assert gap.params["time_decay_floor"] == pytest.approx(1.0)
    assert gap.params["max_stop_pct"] == pytest.approx(4.0)

    news = NewsBreakout(params={"atr_stop_mult": 0.0,
                                "short_size_multiplier": 5.0,
                                "derisk_floor": 5.0})
    assert news.params["atr_stop_mult"] == pytest.approx(0.25)
    assert news.params["short_size_multiplier"] == pytest.approx(1.0)
    assert news.params["derisk_floor"] == pytest.approx(1.0)


def test_param_clamps_inverted_window_and_update_path():
    # Inverted start/cutoff restores the default cutoff, not a dead window.
    news = NewsBreakout(params={"start_time": "14:00",
                                "entry_cutoff_time": "11:00"})
    assert news.params["entry_cutoff_time"] == "15:30"
    # update_strategy path: params.update + _clamp_params only.
    strat = GapAndGo()
    strat.params.update({"stop_atr_mult": "junk", "reward_risk": NAN,
                         "use_premarket_levels": "yes"})
    strat._clamp_params()
    assert strat.params["stop_atr_mult"] == pytest.approx(1.5)
    assert strat.params["reward_risk"] == pytest.approx(2.5)
    assert strat.params["use_premarket_levels"] is True
