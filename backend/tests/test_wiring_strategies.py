"""Regression tests for the strategy wiring audit fix pass.

Each test pins a defect where code existed but was not wired (dead params,
premarket-anchored session math, consumed confirmations, stale per-trade
state, NaN fail-open, class-default params in the pipeline, ...).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.core.domain import OrderSide, Position, Regime, Signal, SignalAction
from app.indicators.ta import enrich
from app.strategies.base import StrategyContext, create_strategies
from app.strategies.bb_squeeze import BollingerBandSqueeze
from app.strategies.bear_momentum import BearMomentum
from app.strategies.entry_intelligence import _entry_location_assessment
from app.strategies.events import EventType, MarketFacts, detect_event_and_facts, rth_session_bars
from app.strategies.gap_and_go import GapAndGo
from app.strategies.momentum import MomentumCross
from app.strategies.news_breakout import NewsBreakout
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.pipeline import SignalPipeline
from app.strategies.pullback_rearm import PullbackRearm
from app.strategies.relative_strength import RelativeStrength
from app.strategies.reversal import VwapReversion
from app.strategies.rsi_reversion import Rsi2Reversion
from app.strategies.trend_pullback import TrendPullback

ET = ZoneInfo("America/New_York")
DAY = "2026-01-06"  # Tuesday


def ctx(position=None, regime=Regime.RANGE, now=None, **kw) -> StrategyContext:
    return StrategyContext(
        position=position, equity=100_000.0, regime=regime,
        now=now or datetime(2026, 1, 6, 11, 0, tzinfo=ET), **kw)


def facts(**kw) -> MarketFacts:
    base = dict(distance_from_vwap_pct=0.0, distance_from_open_pct=0.0,
                distance_from_orb_pct=1.0, volume_z=2.0, gap_pct=3.0,
                is_extended=False, is_rejected=False, is_accepted=True)
    base.update(kw)
    return MarketFacts(**base)


def frame(rows, start=f"{DAY} 09:30", freq="1min"):
    n = len(next(iter(rows.values())))
    idx = pd.date_range(start=pd.Timestamp(start, tz=ET), periods=n, freq=freq)
    return pd.DataFrame(rows, index=idx)


def flat_frame(n=40, start=f"{DAY} 10:00", **cols):
    rows = {"open": [100.0] * n, "high": [100.5] * n, "low": [99.5] * n,
            "close": [100.0] * n, "volume": [50_000.0] * n,
            "ema9": [100.0] * n, "ema20": [100.0] * n, "ema50": [100.0] * n,
            "vwap": [100.0] * n, "atr14": [1.0] * n, "vol_z": [1.0] * n,
            "macd_hist": [0.1] * n, "rsi14": [60.0] * n, "er20": [0.5] * n}
    rows.update(cols)
    return frame(rows, start=start)


# ---------------------------------------------------------------------------
# 1. RTH slicing: events / gap_and_go / news_breakout
# ---------------------------------------------------------------------------

def _premarket_frame():
    prev = frame({"open": [100.0] * 5, "high": [100.5] * 5, "low": [99.5] * 5,
                  "close": [100.0] * 5, "volume": [1e5] * 5,
                  "vwap": [100.0] * 5, "vol_z": [0.0] * 5, "atr14": [1.0] * 5},
                 start="2026-01-05 15:55")
    pm = frame({"open": [90.0, 91.0], "high": [200.0, 200.0], "low": [1.0, 1.0],
                "close": [91.0, 92.0], "volume": [1e5] * 2,
                "vwap": [91.0] * 2, "vol_z": [0.0] * 2, "atr14": [1.0] * 2},
               start=f"{DAY} 08:00")
    rth = frame({"open": [103.0] + [103.5] * 19, "high": [104.0] * 20,
                 "low": [102.0] * 20, "close": [103.5] * 19 + [105.0],
                 "volume": [1e5] * 20, "vwap": [103.5] * 20,
                 "vol_z": [1.0] * 20, "atr14": [1.0] * 20},
                start=f"{DAY} 09:30")
    return pd.concat([prev, pm, rth])


def test_events_gap_and_orb_from_rth_not_premarket():
    df = _premarket_frame()
    _event, f = detect_event_and_facts("TEST", df)
    assert f.gap_pct == pytest.approx(3.0)               # RTH open 103 vs prev close 100
    assert f.distance_from_open_pct == pytest.approx((105 / 103 - 1) * 100)
    assert f.distance_from_orb_pct == pytest.approx((105 / 104 - 1) * 100)  # OR high 104, not PM 200
    today_rth, prev_rth = rth_session_bars(df)
    assert len(today_rth) == 20 and float(prev_rth["close"].iloc[-1]) == 100.0


def test_events_premarket_only_has_no_gap_or_orb():
    df = _premarket_frame().iloc[:7]  # prev day + premarket, no RTH yet
    _event, f = detect_event_and_facts("TEST", df)
    assert f.gap_pct == 0.0 and f.distance_from_orb_pct is None


def test_gap_and_go_fallback_gap_from_rth_open():
    prev = frame({"open": [100.0] * 3, "high": [100.5] * 3, "low": [99.5] * 3,
                  "close": [100.0] * 3, "volume": [1e5] * 3, "ema9": [100.0] * 3,
                  "ema20": [100.0] * 3, "vwap": [100.0] * 3, "vol_z": [0.0] * 3,
                  "atr14": [1.0] * 3}, start="2026-01-05 15:57")
    pm = frame({"open": [100.0], "high": [100.5], "low": [99.5], "close": [100.0],
                "volume": [1e5], "ema9": [100.0], "ema20": [100.0], "vwap": [100.0],
                "vol_z": [0.0], "atr14": [1.0]}, start=f"{DAY} 08:00")
    # RTH open 103 (gap +3%); premarket open 100 would give no gap at all.
    rth = frame({"open": [103.0] + [103.2] * 10, "high": [103.6] * 11,
                 "low": [102.8] * 11, "close": [103.2] * 10 + [103.5],
                 "volume": [1e5] * 11, "ema9": [103.2] * 11, "ema20": [103.0] * 11,
                 "vwap": [103.0] * 11, "vol_z": [2.0] * 11, "atr14": [1.0] * 11},
                start=f"{DAY} 09:30")
    df = pd.concat([prev, pm, rth])
    strat = GapAndGo()
    sig = strat.on_bar(ctx(regime=Regime.TREND_UP,
                           now=datetime(2026, 1, 6, 9, 40, tzinfo=ET),
                           mover_change_pct=0.0), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def _news_frame():
    pm = frame({"open": [120.0], "high": [130.0], "low": [119.0], "close": [120.0],
                "volume": [1e5], "vwap": [120.0], "atr14": [1.0], "vol_z": [2.0]},
               start=f"{DAY} 08:00")
    rth = frame({"open": [102.5] + [103.2] * 29, "high": [103.2] * 30,
                 "low": [102.4] * 30, "close": [103.0] * 29 + [103.5],
                 "volume": [1e5] * 30, "vwap": [102.0] * 30, "atr14": [1.0] * 30,
                 "vol_z": [2.0] * 30}, start=f"{DAY} 09:30")
    return pd.concat([pm, rth])


def test_news_breakout_session_levels_from_rth():
    strat = NewsBreakout()
    # Research spec: catalyst volume floor is vol_z >= 3.0 (was 2.0).
    assert NewsBreakout.default_params["min_vol_z"] == 3.0
    assert strat.on_bar(ctx(regime=Regime.TREND_UP, event_type=EventType.SHOCK,
                            facts=facts(volume_z=2.0),
                            now=datetime(2026, 1, 6, 10, 0, tzinfo=ET)),
                        "TEST", _news_frame()) is None
    sig = strat.on_bar(ctx(regime=Regime.TREND_UP, event_type=EventType.SHOCK,
                           facts=facts(volume_z=3.0),
                           now=datetime(2026, 1, 6, 10, 0, tzinfo=ET)),
                       "TEST", _news_frame())
    # Premarket open 120 / high 130 would block close>=open and the breakout
    # test; RTH open 102.5 / high 103.2 allow it.
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


# ---------------------------------------------------------------------------
# 2. reversal end_time enforced
# ---------------------------------------------------------------------------

def _reversal_frame(end="11:00"):
    n = 10
    rows = {"open": [100.0] * n, "high": [100.2] * n, "low": [99.6] * n,
            "close": [100.0] * n, "volume": [1e5] * n, "vwap": [103.0] * n,
            "atr14": [1.0] * n, "vol_z": [0.0] * n,
            "ema9": [0.0] * n, "ema20": [0.0] * n, "ema50": [0.0] * n}
    df = frame(rows, start=f"{DAY} 09:50")
    df.iloc[-1, df.columns.get_loc("open")] = 99.8
    df.iloc[-1, df.columns.get_loc("low")] = 99.5
    df.iloc[-1, df.columns.get_loc("high")] = 100.1
    df.iloc[-2, df.columns.get_loc("low")] = 99.4  # stabilized: higher low
    # shift so the last bar lands at `end`
    end_ts = pd.Timestamp(f"{DAY} {end}", tz=ET)
    df.index = pd.date_range(end=end_ts, periods=n, freq="1min")
    return df


def test_reversal_end_time_cutoff_enforced():
    strat = VwapReversion()
    f = facts(distance_from_vwap_pct=-3.0, volume_z=0.0, gap_pct=0.0)
    sig = strat.on_bar(ctx(event_type=EventType.REVERSAL, facts=f,
                           now=datetime(2026, 1, 6, 11, 0, tzinfo=ET)),
                       "TEST", _reversal_frame("11:00"))
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    strat2 = VwapReversion()
    late = strat2.on_bar(ctx(event_type=EventType.REVERSAL, facts=f,
                             now=datetime(2026, 1, 6, 14, 35, tzinfo=ET)),
                         "TEST", _reversal_frame("14:35"))
    assert late is None  # end_time 14:30 was defined but never read


# ---------------------------------------------------------------------------
# 3. base param validation / chop floor / null times
# ---------------------------------------------------------------------------

def test_chop_reward_risk_not_floored_to_min_reward_risk():
    strat = OpeningRangeBreakout(params={"chop_reward_risk": 0.75, "reward_risk": 0.5})
    assert strat.params["chop_reward_risk"] == 0.75
    assert strat.params["reward_risk"] == 1.2  # normal RR floor still applies
    assert OpeningRangeBreakout(params={"chop_reward_risk": 0.1}).params["chop_reward_risk"] == 0.5


def test_param_validation_unknown_and_invalid():
    strat = OpeningRangeBreakout(params={
        "bogus_param": 1, "entry_cutoff_time": None, "start_time": "junk",
        "min_vol_z": "not-a-number", "long_confirmation": "yes"})
    assert "bogus_param" not in strat.params
    assert strat.params["entry_cutoff_time"] == "13:30"   # default, not crash/None
    assert strat.params["start_time"] == "09:45"          # default 09:30 clamped to hard start
    assert strat.params["min_vol_z"] == 1.0
    assert strat.params["long_confirmation"] is True


def test_create_strategies_unknown_name_ignored_not_crash():
    names = {s.name for s in create_strategies({"no_such_strategy": {"enabled": False}})}
    assert "orb" in names and "no_such_strategy" not in names


def test_describe_surfaces_traits_metadata():
    traits = BollingerBandSqueeze().describe()["traits"]
    assert traits["is_breakout"] is True
    assert traits["hard_entry_start"] == "09:30"


# ---------------------------------------------------------------------------
# 4. bb_squeeze: _traded, peek/consume, volatile independence
# ---------------------------------------------------------------------------

def _squeeze_seq(extra=1):
    rng = np.random.default_rng(77)
    n = 129 + extra
    flat = 100.0 + rng.normal(0, 0.04, 127).cumsum() * 0.01
    closes = np.concatenate([flat, [flat[-1] * 1.006, flat[-1] * 1.010],
                             [flat[-1] * 1.012] * extra])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    vol = np.concatenate([50_000.0 * rng.lognormal(0, 0.25, 127),
                          [400_000.0, 120_000.0], [120_000.0] * extra])
    idx = pd.date_range(start=pd.Timestamp(f"{DAY} 09:30", tz=ET), periods=n, freq="1min")
    df = enrich(pd.DataFrame({"open": opens, "high": np.maximum(opens, closes) * 1.0004,
                              "low": np.minimum(opens, closes) * 0.9996,
                              "close": closes, "volume": vol}, index=idx))
    df["atr14"] = 0.5
    return df


def test_bb_traded_defined_and_marked_on_approval():
    strat = BollingerBandSqueeze()
    assert strat._traded == set()
    strat.note_entry_result("test", datetime(2026, 1, 6).date(), approved=True)
    assert ("TEST", datetime(2026, 1, 6).date()) in strat._traded
    strat.reset()
    assert strat._traded == set()


def test_bb_confirmation_peeked_not_consumed_by_rejecting_gate():
    # use_trend_filter=False: VOLATILE no longer vetoes (derisk spec) -- it
    # emits at 0.5x the calm size, and the confirmation is consumed on
    # signal return so it cannot re-emit on later bars.
    params = {"width_percentile_threshold": 0.95, "use_trend_filter": False}
    df = _squeeze_seq(extra=1)
    breakout, confirm, nxt = df.iloc[:128], df.iloc[:129], df.iloc[:130]
    def now(d):
        return d.index[-1].to_pydatetime()
    # Calm replay of the same sequence for the underisked baseline.
    calm = BollingerBandSqueeze(params=params)
    assert calm.on_bar(ctx(now=now(breakout)), "TEST", breakout) is None
    sig_calm = calm.on_bar(ctx(now=now(confirm)), "TEST", confirm)
    assert sig_calm is not None and sig_calm.action == SignalAction.ENTER_LONG

    strat = BollingerBandSqueeze(params=params)
    assert strat.on_bar(ctx(now=now(breakout)), "TEST", breakout) is None
    sig = strat.on_bar(ctx(regime=Regime.VOLATILE, now=now(confirm)), "TEST", confirm)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert sig.dynamic_size_multiplier == pytest.approx(
        0.5 * sig_calm.dynamic_size_multiplier)
    # consumed on signal return: neither the next bar nor a replay re-emits
    assert strat.on_bar(ctx(now=now(nxt)), "TEST", nxt) is None
    assert strat.on_bar(ctx(regime=Regime.VOLATILE, now=now(confirm)),
                        "TEST", confirm) is None


# ---------------------------------------------------------------------------
# 5. pipeline instance params
# ---------------------------------------------------------------------------

class _Model:
    def score_action(self, features, action):
        return 0.9


def test_pipeline_volatile_derisk_uses_instance_params():
    df = flat_frame(5)
    for skip, expected in ((True, 0.6), (False, 1.0)):
        strat = RelativeStrength(params={"skip_volatile_regime": skip})
        sig = Signal(symbol="TEST", action=SignalAction.ENTER_LONG, confidence=0.8,
                     strategy="relative_strength", reason="t", price=100.0,
                     stop_loss=98.0)
        pipe = SignalPipeline(_Model(), ml_threshold=0.0)
        accepted, _ = pipe.process("TEST", df, [sig], Regime.VOLATILE,
                                   features=pd.Series(dtype=float),
                                   strategies=[strat])
        assert accepted and accepted[0].dynamic_size_multiplier == pytest.approx(expected)


# ---------------------------------------------------------------------------
# 6. NaN fail-closed
# ---------------------------------------------------------------------------

def test_entry_location_nan_fails_closed():
    for price, vwap, atr in [(math.nan, 100.0, 1.0), (100.0, math.nan, 1.0),
                             (100.0, 100.0, math.nan), (100.0, math.inf, 1.0)]:
        ok, _ = _entry_location_assessment("TEST", price, vwap, atr, OrderSide.BUY)
        assert ok is False


def _rs_frame(atr=1.0, vwap=100.5):
    df = flat_frame(40, start=f"{DAY} 10:21")
    df["close"] = 100.0
    df.iloc[-1, df.columns.get_loc("close")] = 101.0
    df["high"] = 100.5
    df["low"] = 99.5
    df["vwap"] = vwap
    df["atr14"] = atr
    return df


def _rs_ctx(**kw):
    return ctx(regime=Regime.TREND_UP, event_type=EventType.RELATIVE_LAG,
               facts=facts(distance_from_vwap_pct=0.5), rs_score=0.9, **kw)


def test_relative_strength_nan_atr_no_signal():
    assert RelativeStrength().on_bar(_rs_ctx(), "TEST", _rs_frame()) is not None
    assert RelativeStrength().on_bar(_rs_ctx(), "TEST", _rs_frame(atr=math.nan)) is None
    assert RelativeStrength().on_bar(_rs_ctx(), "TEST", _rs_frame(vwap=math.nan)) is None


def test_reversal_and_orb_nan_atr_no_signal():
    f = facts(distance_from_vwap_pct=-3.0, volume_z=0.0, gap_pct=0.0)
    df = _reversal_frame("11:00")
    df["atr14"] = math.nan
    assert VwapReversion().on_bar(ctx(event_type=EventType.REVERSAL, facts=f),
                                  "TEST", df) is None
    orb_df = _orb_frame()
    orb_df["atr14"] = math.nan
    _e, of = detect_event_and_facts("NVDA", _orb_frame())
    assert OpeningRangeBreakout().on_bar(
        ctx(regime=Regime.TREND_UP, event_type=EventType.EXPANSION, facts=of),
        "NVDA", orb_df) is None


# ---------------------------------------------------------------------------
# 7/8. stale state, target lifecycle, other-strategy position
# ---------------------------------------------------------------------------

def _orb_frame():
    n = 30
    closes = [51.0] * n
    closes[-1] = 53.5
    highs = [52.0] * n
    highs[-1] = 53.8
    lows = [50.0] * n
    lows[-1] = 53.0
    opens = [50.5] * n
    opens[-1] = 52.5
    return frame({"open": opens, "high": highs, "low": lows, "close": closes,
                  "vwap": [52.5] * n, "atr14": [0.5] * n,
                  "vol_z": [1.8] * (n - 1) + [2.5], "volume": [1e5] * n},
                 start=f"{DAY} 09:30")


def test_target_lifecycle_pending_approved_active_flat():
    strat = MomentumCross()
    strat._set_target("TEST", 110.0, risk=4.0)
    assert strat._targets["TEST"] == 110.0
    strat._clear_flat_state("TEST")            # pending: kept awaiting decision
    assert strat._targets["TEST"] == 110.0
    strat.note_entry_result("TEST", datetime(2026, 1, 6).date(), approved=False)
    assert "TEST" not in strat._targets        # rejected: discarded

    strat._set_target("TEST", 112.0, risk=4.0)
    strat.note_entry_result("TEST", datetime(2026, 1, 6).date(), approved=True)
    strat._set_target("TEST", 999.0)           # overwrite guard
    assert strat._targets["TEST"] == 112.0
    strat._clear_flat_state("TEST")            # approved, unfilled: kept
    assert strat._targets["TEST"] == 112.0
    strat._note_own_position("TEST")
    strat._clear_flat_state("TEST")            # was active, now flat: cleared
    assert "TEST" not in strat._targets and "TEST" not in strat._entry_risk


def test_stale_state_cleared_when_flat():
    today = datetime(2026, 1, 6).date()
    cases = []
    mom = MomentumCross()
    mom._scaled_out.add(("TEST", today))
    mom._vwap_fade_count["TEST"] = 2
    cases.append((mom, flat_frame(40), ctx()))
    bear = BearMomentum()
    bear._scaled_out.add(("TEST", today))
    bear._breakeven.add(("TEST", today))
    cases.append((bear, flat_frame(40), ctx()))
    bb = BollingerBandSqueeze()
    bb._vwap_fade_count["TEST"] = 2
    cases.append((bb, flat_frame(5), ctx()))
    news = NewsBreakout()
    news._vwap_fade_count["TEST"] = 2
    cases.append((news, _news_frame(), ctx(event_type=EventType.SHOCK, facts=facts())))
    trend = TrendPullback()
    trend._vwap_fade_count["TEST"] = 2
    cases.append((trend, flat_frame(5), ctx()))
    rev = VwapReversion()
    rev._scaled_out.add(("TEST", today))
    cases.append((rev, _reversal_frame("11:00"),
                  ctx(event_type=EventType.REVERSAL,
                      facts=facts(distance_from_vwap_pct=-3.0, volume_z=0.0, gap_pct=0.0))))
    orb = OpeningRangeBreakout()
    orb._scaled_out.add(("TEST", today))
    orb._vwap_fade_count["TEST"] = 2
    _e, of = detect_event_and_facts("TEST", _orb_frame())
    cases.append((orb, _orb_frame(), ctx(regime=Regime.TREND_UP,
                                         event_type=EventType.EXPANSION, facts=of)))
    for strat, df, c in cases:
        strat.on_bar(c, "TEST", df)
        assert getattr(strat, "_scaled_out", set()) == set(), strat.name
        assert getattr(strat, "_breakeven", set()) == set(), strat.name
        assert getattr(strat, "_vwap_fade_count", {}) == {}, strat.name


def test_no_entry_generation_while_other_strategy_holds():
    other = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                     market_price=101.0, strategy="momentum")
    # news / RS / reversal / orb setups that signal when flat:
    assert NewsBreakout().on_bar(
        ctx(position=other, regime=Regime.TREND_UP, event_type=EventType.SHOCK,
            facts=facts()), "TEST", _news_frame()) is None
    assert RelativeStrength().on_bar(_rs_ctx(position=other), "TEST", _rs_frame()) is None
    f = facts(distance_from_vwap_pct=-3.0, volume_z=0.0, gap_pct=0.0)
    assert VwapReversion().on_bar(
        ctx(position=other, event_type=EventType.REVERSAL, facts=f),
        "TEST", _reversal_frame("11:00")) is None
    _e, of = detect_event_and_facts("NVDA", _orb_frame())
    assert OpeningRangeBreakout().on_bar(
        ctx(position=other, regime=Regime.TREND_UP, event_type=EventType.EXPANSION,
            facts=of), "NVDA", _orb_frame()) is None
    # rsi2: valid dip setup when flat, blocked when another strategy holds
    assert Rsi2Reversion().on_bar(ctx(), "TEST", _rsi_frame()) is not None
    assert Rsi2Reversion().on_bar(ctx(position=other), "TEST", _rsi_frame()) is None


def test_bear_breakeven_uses_initial_risk_not_ratcheted_stop():
    strat = BearMomentum()
    pos = Position(symbol="TEST", qty=-10, avg_entry_price=100.0, market_price=95.5,
                   strategy="bear_momentum", stop_loss=99.0, initial_risk=4.0,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    df = flat_frame(40)
    df["close"] = 95.5
    # +4.5 profit = 1.125R of initial risk (not armed); vs ratcheted stop
    # distance 1.0 it would be 4.5R and arm immediately.
    assert strat.on_bar(ctx(position=pos), "TEST", df) is None
    assert strat._breakeven == set()
    df2 = flat_frame(40)
    df2["close"] = 100.5
    pos.market_price = 100.5
    sig = strat.on_bar(ctx(position=pos), "TEST", df2)
    assert sig is None or "Breakeven" not in sig.reason


def test_bear_reward_risk_target_scale_out_wired():
    strat = BearMomentum()
    strat._set_target("TEST", 94.0, risk=3.0)
    strat.note_entry_result("TEST", datetime(2026, 1, 6).date(), approved=True)
    pos = Position(symbol="TEST", qty=-10, avg_entry_price=100.0, market_price=93.5,
                   strategy="bear_momentum", stop_loss=103.0, initial_risk=3.0,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    df = flat_frame(40)
    df["close"] = 93.5
    sig = strat.on_bar(ctx(position=pos), "TEST", df)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF


# ---------------------------------------------------------------------------
# 9. dead params wired
# ---------------------------------------------------------------------------

def _trend_frame():
    df = flat_frame(5, start=f"{DAY} 10:56")
    df["ema20"] = 101.0
    df["ema50"] = 100.0
    df["ema9"] = 101.1
    df["vwap"] = 100.5
    df["er20"] = 0.5
    df["rsi14"] = 50.0
    df["vol_z"] = 0.0
    df.iloc[-2, df.columns.get_loc("low")] = 100.9
    last = {"open": 100.9, "high": 101.3, "low": 100.8, "close": 101.2}
    for k, v in last.items():
        df.iloc[-1, df.columns.get_loc(k)] = v
    return df


def test_trend_stop_atr_buffer_and_entry_cutoff_wired():
    base = {"min_wick_ratio": 0.1, "max_stop_atr": 3.0}
    # Swing stop: pullback swing low - <=0.25 ATR, capped 1.25 ATR
    # from entry (flat frame atr14 makes the cap bind at 99.95).
    sig = TrendPullback(params={**base, "stop_atr_buffer": 0.75}).on_bar(
        ctx(regime=Regime.TREND_UP), "TEST", _trend_frame())
    assert sig is not None and sig.stop_loss == pytest.approx(99.95)
    sig2 = TrendPullback(params={**base, "stop_atr_buffer": 0.25}).on_bar(
        ctx(regime=Regime.TREND_UP), "TEST", _trend_frame())
    assert sig2 is not None and sig2.stop_loss == pytest.approx(99.95)
    # entry_cutoff_time in defaults and read (preset sync unknown-param bug)
    assert "entry_cutoff_time" in TrendPullback.default_params
    assert "entry_cutoff_time" in RelativeStrength.default_params
    late = TrendPullback(params={**base, "entry_cutoff_time": "10:30"}).on_bar(
        ctx(regime=Regime.TREND_UP), "TEST", _trend_frame())
    assert late is None


def _rsi_frame(ema50_rising=True, close=100.0, rsi2=3.0, atr=0.05):
    n = 75
    df = flat_frame(n, start=f"{DAY} 09:46")
    df["ema50"] = np.linspace(98.0, 99.0, n) if ema50_rising else np.linspace(99.0, 98.0, n)
    df["ema20"] = 100.5
    df["vwap"] = close - 0.05
    df["atr14"] = atr
    df["rsi2"] = rsi2
    df["close"] = close
    df["open"] = close - 0.1
    df["low"] = close - 0.05
    df["high"] = close + 0.05
    df.iloc[-2, df.columns.get_loc("low")] = close - 0.3  # stabilized
    return df


def test_rsi_ema_slope_and_min_stop_pct_wired():
    sig = Rsi2Reversion().on_bar(ctx(), "TEST", _rsi_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    # min_stop_pct floor (research spec 0.35%): 0.35% of 100 = 0.35 >
    # atr_stop_mult*atr = 1.25*0.05 = 0.0625, so the floor binds.
    assert Rsi2Reversion.default_params["min_stop_pct"] == 0.0035
    assert sig.stop_loss == pytest.approx(100.0 - 0.35)
    # falling EMA50 over ema_slope_lookback: no dip-buy
    assert Rsi2Reversion().on_bar(ctx(), "TEST", _rsi_frame(ema50_rising=False)) is None


def test_rsi_profit_gate_measured_vs_actual_stop():
    strat = Rsi2Reversion()
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0, market_price=103.0,
                   strategy="rsi2_reversion", stop_loss=99.9, initial_risk=2.0,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    # Profit gate is rsi2_profit_r 0.5R of the 2.0 initial risk (= +1.0),
    # measured vs initial risk -- not the ratcheted 0.1 stop distance and
    # not atr. +0.9 = 0.45R: hold.
    assert Rsi2Reversion.default_params["rsi2_profit_r"] == 0.5
    df = _rsi_frame(close=100.9, rsi2=90.0, atr=1.0)
    assert strat.on_bar(ctx(position=pos), "TEST", df) is None
    # +3.0 = 1.5R clears 0.5R: scale out half (default on), then the next
    # trigger full-exits rather than micro-slicing again.
    df2 = _rsi_frame(close=103.0, rsi2=90.0, atr=1.0)
    sig = strat.on_bar(ctx(position=pos), "TEST", df2)
    assert sig is not None and sig.action == SignalAction.SCALE_OUT_HALF
    df3 = _rsi_frame(close=103.6, rsi2=90.0, atr=1.0)
    sig2 = strat.on_bar(ctx(position=pos), "TEST", df3)
    assert sig2 is not None and sig2.action == SignalAction.EXIT


def test_orb_hidden_params_promoted_and_max_ext_zero_unnested():
    for key in ("regime_adaptive_continuation", "skip_range_regime",
                "midday_max_stretch_atr", "vwap_fade_atr", "vwap_fade_bars",
                "start_time", "block_lunch"):
        assert key in OpeningRangeBreakout.default_params, key
    _e, of = detect_event_and_facts("NVDA", _orb_frame())
    def c():
        return ctx(regime=Regime.TREND_UP, event_type=EventType.EXPANSION, facts=of)
    # max_ext=0 must not disable max_dist_orb (close-or_high=1.5 > 1.0*atr)
    strat = OpeningRangeBreakout(params={"max_ext_vwap_atr_long": 0.0,
                                         "max_dist_orb_atr": 1.0})
    assert strat.on_bar(c(), "NVDA", _orb_frame()) is None
    # ... nor the location check (stretch (53.5-50)/0.5 = 7 ATR > 3.5)
    df = _orb_frame()
    df["vwap"] = 50.0
    strat2 = OpeningRangeBreakout(params={"max_ext_vwap_atr_long": 0.0})
    assert strat2.on_bar(c(), "NVDA", df) is None
    # and with both satisfied it still fires
    strat3 = OpeningRangeBreakout(params={"max_ext_vwap_atr_long": 0.0})
    assert strat3.on_bar(c(), "NVDA", _orb_frame()) is not None


# ---------------------------------------------------------------------------
# 10/11. pullback_rearm + momentum entry delay
# ---------------------------------------------------------------------------

def _pullback_frame():
    closes = np.linspace(10.0, 12.0, 40)
    closes[36], closes[37], closes[38], closes[39] = 11.2, 11.3, 11.1, 11.8
    return frame({"open": closes - 0.05, "high": closes + 0.10, "low": closes - 0.10,
                  "close": closes, "ema9": [11.5] * 40, "ema20": [11.0] * 40,
                  "vwap": [10.5] * 40, "atr14": [0.3] * 40, "vol_z": [1.5] * 40},
                 start=f"{DAY} 09:30")


def _pullback_ctx(now=None, **kw):
    return ctx(regime=Regime.TREND_UP, daily_sma20=10.0,
               now=now or datetime(2026, 1, 6, 10, 15, tzinfo=ET), **kw)


def test_pullback_uppercase_trail_and_count_cap():
    strat = PullbackRearm()
    sig = strat.on_bar(_pullback_ctx(), "nvd", _pullback_frame())
    assert sig is not None and sig.symbol == "NVD"
    assert sig.trail_stop_dist == pytest.approx(1.5 * 0.3)  # trailing_stop_atr_mult
    strat.note_entry_result("nvd", datetime(2026, 1, 6).date(), approved=True)
    assert strat._traded[("NVD", datetime(2026, 1, 6).date())] == 1
    # max_entries_per_day=1 cap holds even long after relock would expire
    later = _pullback_ctx(now=datetime(2026, 1, 6, 12, 15, tzinfo=ET),
                          trades_today_by_strategy={"pullback_rearm": {"NVD": 50.0}},
                          last_trade_exit_at={("pullback_rearm", "NVD"):
                                              datetime(2026, 1, 6, 10, 30, tzinfo=ET)})
    assert strat.on_bar(later, "NVD", _pullback_frame()) is None


def test_pullback_relock_spacing_with_max_two():
    strat = PullbackRearm(params={"max_entries_per_day": 2})
    strat.note_entry_result("NVD", datetime(2026, 1, 6).date(), approved=True)
    exit_at = datetime(2026, 1, 6, 10, 10, tzinfo=ET)
    kw = dict(trades_today_by_strategy={"pullback_rearm": {"NVD": -20.0}},
              last_trade_exit_at={("pullback_rearm", "NVD"): exit_at})
    # 5 min after a loss exit: relock (20m) blocks despite count headroom
    assert strat.on_bar(_pullback_ctx(now=exit_at + timedelta(minutes=5), **kw),
                        "NVD", _pullback_frame()) is None
    # 30 min after: relock expired, count 1 < 2, entry allowed again
    sig = strat.on_bar(_pullback_ctx(now=exit_at + timedelta(minutes=30), **kw),
                       "NVD", _pullback_frame())
    assert sig is not None


def test_pullback_min_pullback_bars_and_lookback_wired():
    df = _pullback_frame()
    df.iloc[-5, df.columns.get_loc("low")] = 10.6  # below ema20-atr held-structure
    assert PullbackRearm().on_bar(_pullback_ctx(), "NVD", df) is not None
    wide = PullbackRearm(params={"min_pullback_bars": 5})
    assert wide.on_bar(_pullback_ctx(), "NVD", df) is None
    # rearm lookback: no higher high in prior window -> not a pullback
    df2 = _pullback_frame()
    df2["high"] = 11.7
    df2.iloc[-1, df2.columns.get_loc("high")] = 11.9
    assert PullbackRearm().on_bar(_pullback_ctx(), "NVD", df2) is None


def _momentum_frame():
    df = flat_frame(30, start=f"{DAY} 09:06")
    df["open"] = 100.5
    df["close"] = 100.0
    df["ema20"] = 99.5
    df["ema9"] = 99.4
    df["vwap"] = 99.0
    df["macd_hist"] = 0.1
    df.iloc[-1, df.columns.get_loc("ema9")] = 99.8
    df.iloc[-1, df.columns.get_loc("open")] = 99.9
    df.iloc[-1, df.columns.get_loc("macd_hist")] = 0.2
    return df  # last bar 09:35 ET, 5 min after open


def test_momentum_entry_delay_separate_from_incubation():
    now = datetime(2026, 1, 6, 9, 35, tzinfo=ET)
    def c():
        return ctx(regime=Regime.TREND_UP, now=now)
    # explicit entry_delay 0: enter at 09:35 despite 15m incubation shield
    sig = MomentumCross(params={"incubation_minutes": 15.0,
                                "entry_delay_minutes": 0.0}).on_bar(c(), "TEST", _momentum_frame())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    # Entry delay has its own explicit default (15m) and never inherits
    # incubation: zeroing the post-entry shield does not open entries at
    # 09:35 (5m after the open).
    assert MomentumCross.default_params["entry_delay_minutes"] == 15.0
    assert MomentumCross(params={"incubation_minutes": 15.0}).on_bar(
        c(), "TEST", _momentum_frame()) is None
    assert MomentumCross(params={"incubation_minutes": 0.0}).on_bar(
        c(), "TEST", _momentum_frame()) is None
    # Both explicitly zero: entry allowed at 09:35.
    sig2 = MomentumCross(params={"incubation_minutes": 0.0,
                                 "entry_delay_minutes": 0.0}).on_bar(
        c(), "TEST", _momentum_frame())
    assert sig2 is not None and sig2.action == SignalAction.ENTER_LONG
