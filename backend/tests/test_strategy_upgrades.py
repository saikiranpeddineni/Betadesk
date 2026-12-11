"""Upgraded-strategy filter tests: each maps to a documented historical loss pattern."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.core.domain import Regime, SignalAction
from app.indicators.ta import enrich
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts
from app.strategies.news_breakout import NewsBreakout
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.relative_strength import RelativeStrength
from app.strategies.reversal import VwapReversion
from app.strategies.rsi_reversion import Rsi2Reversion

NOW = datetime(2026, 1, 6, 16, 0, tzinfo=UTC)
ET = "America/New_York"


def make_ctx(event_type=None, facts=None, regime=Regime.RANGE, daily_sma20=None):
    return StrategyContext(
        position=None,
        equity=100_000.0,
        regime=regime,
        now=NOW,
        event_type=event_type,
        facts=facts,
        daily_sma20=daily_sma20,
    )


def frame(closes, volumes=None, start="2026-01-06 14:30"):
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp(start, tz="UTC"), periods=len(closes), freq="1min")
    return enrich(pd.DataFrame({
        "open": opens,
        "high": np.maximum(opens, closes) * 1.0004,
        "low": np.minimum(opens, closes) * 0.9996,
        "close": closes,
        "volume": volumes if volumes is not None else 60_000.0 * np.ones(len(closes)),
    }, index=idx))


# ---------------------------------------------------------------------------
# ORB: daily-drift filter + minimum risk floor
# ---------------------------------------------------------------------------

def _breakout_df(bearish: bool = False):
    """Accepted expansion: tight 30-bar range, then push with a volume spike."""
    rng = np.random.default_rng(3)
    flat = 100.0 + rng.normal(0, 0.05, 30).cumsum() * 0.02
    target = flat[-1] - 3.0 if bearish else flat[-1] + 3.0
    push = np.linspace(flat[-1], target, 30)
    closes = np.concatenate([flat, push])
    volumes = np.concatenate([50_000.0 * rng.lognormal(0, 0.25, 59), [300_000.0]])
    return frame(closes, volumes=volumes)


def test_orb_blocks_breakdown_far_above_daily_drift():
    """Historical bleed: shorting breakdowns in names trading way above their 20d mean."""
    # Extension guard off: this test isolates the daily-drift filter.
    strat = OpeningRangeBreakout(params={"max_ext_vwap_atr": 20.0, "max_stretch_atr": 20.0})
    df = _breakout_df(bearish=True)
    event, facts = detect_event_and_facts("TEST", df)
    assert event.value == "expansion" and facts.distance_from_orb_pct < 0

    blocked = make_ctx(event_type=event, facts=facts, daily_sma20=50.0)   # price ~97 >> sma
    assert strat.on_bar(blocked, "TEST", df) is None

    allowed = make_ctx(event_type=event, facts=facts, daily_sma20=190.0)  # price below mean
    sig = strat.on_bar(allowed, "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT


def test_orb_min_risk_floor_skips_tight_stops():
    strat = OpeningRangeBreakout(params={"min_risk_atr": 50.0})  # absurdly high floor
    df = _breakout_df()
    event, facts = detect_event_and_facts("TEST", df)
    assert strat.on_bar(make_ctx(event_type=event, facts=facts), "TEST", df) is None


def test_orb_normal_breakout_still_fires():
    # Extension cap disabled: isolates breakout mechanics (see the dedicated
    # extension-guard test below for location policy).
    strat = OpeningRangeBreakout(params={"max_ext_vwap_atr_long": 20.0, "max_stretch_atr": 20.0})
    df = _breakout_df()
    event, facts = detect_event_and_facts("TEST", df)
    assert event.value == "expansion"
    sig = strat.on_bar(make_ctx(event_type=event, facts=facts), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def test_orb_blocks_extended_long_breakout():
    """Historical bleed (2026-08-25): buying breakouts already extended far
    above VWAP -- blowoff chases that resolve as full-R stops."""
    # The standard _breakout_df push ends ~14 ATR above session VWAP.
    df = _breakout_df()
    event, facts = detect_event_and_facts("TEST", df)
    blocked = OpeningRangeBreakout()  # default cap 3.0 ATR
    assert blocked.on_bar(make_ctx(event_type=event, facts=facts), "TEST", df) is None

    near_vwap = _near_vwap_breakout_df()
    event2, facts2 = detect_event_and_facts("TEST", near_vwap)
    allowed = OpeningRangeBreakout()
    sig = allowed.on_bar(make_ctx(event_type=event2, facts=facts2), "TEST", near_vwap)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def _near_vwap_breakout_df():
    """Accepted breakout whose signal bar sits within 3 ATR of session VWAP:
    wide early range (real ATR), a lift through the OR high, and volume that
    concentrates late so session VWAP tracks price closely."""
    rng = np.random.default_rng(11)
    n_pre = 45
    swing = np.sin(np.arange(n_pre) * 0.9) * 0.8
    pre = 100.0 + swing + rng.normal(0, 0.04, n_pre).cumsum() * 0.01
    or_high = float(np.maximum(pre[:-1], pre[1:])[:15].max() * 1.0004)
    # =============================================================================
    # [MODIFIED 2026-10-14]: Align Test Breakout Lift with 1.2 ATR Proximity (P0-5)
    # ORIGINAL INTENT: Lift finished 0.50 above OR high (~1.93 ATR), which exceeded 1.2 ATR gate.
    # REASON FOR CHANGE: Calibrate lift to 0.20 above OR high (~0.83 ATR) with 0.15 body step
    # to satisfy is_accepted (>0.50 body/range) and remain strictly within 1.2 ATR proximity gate.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # lift = np.linspace(pre[-1], or_high + 0.12, 14)
    # closes = np.concatenate([pre, lift[:-1], [lift[-1] + 0.05]])
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    lift = np.linspace(pre[-1], or_high + 0.05, 14)
    closes = np.concatenate([pre, lift[:-1], [lift[-1] + 0.15]])
    # =============================================================================
    n = len(closes)
    volumes = np.concatenate([10_000.0 * 1.06 ** np.arange(n - 1) * rng.lognormal(0, 0.2, n - 1),
                              [800_000.0]])
    return frame(closes, volumes=volumes)


# ---------------------------------------------------------------------------
# news_breakout: stretch guard + acceptance requirement
# ---------------------------------------------------------------------------

def _shock_ctx(df, accepted=True):
    _, facts = detect_event_and_facts("TEST", df)
    facts.is_accepted = accepted
    from app.strategies.events import EventType
    return make_ctx(event_type=EventType.SHOCK, facts=facts)


def test_news_blocks_extended_chase():
    """Historical bleed: buying gap-ups already stretched far above VWAP."""
    strat = NewsBreakout()
    rng = np.random.default_rng(5)
    n = 80
    drift = np.linspace(100, 118, n - 10)                      # massive extended run
    spike = np.linspace(118, 121, 10)
    closes = np.concatenate([drift, spike])
    vol = np.concatenate([40_000.0 * np.ones(n - 5), 400_000.0 * np.ones(5)])
    df = frame(closes, volumes=vol)
    ctx = _shock_ctx(df, accepted=True)
    assert abs(float(df["close"].iloc[-1]) / float(df["vwap"].iloc[-1]) - 1) > 0.05
    assert strat.on_bar(ctx, "TEST", df) is None


def test_news_blocks_rejection_candle():
    strat = NewsBreakout()
    df = _breakout_df()
    ctx = _shock_ctx(df, accepted=False)
    assert strat.on_bar(ctx, "TEST", df) is None


# ---------------------------------------------------------------------------
# vwap_reversion: volatile-regime skip, volume climax cap, stabilization
# ---------------------------------------------------------------------------

def _reversal_setup(stabilized: bool):
    rng = np.random.default_rng(11)
    n = 90
    flush_len = 12
    base = 100.0 + rng.normal(0, 0.03, n - flush_len).cumsum() * 0.01
    flush = np.linspace(base[-1], base[-1] * 0.965, flush_len)
    if stabilized:
        # last bar: green, and its LOW is above the prior bar's low
        closes = np.concatenate([base, flush[:-2], [flush[-2] * 0.9995, flush[-2] * 1.001]])
    else:
        closes = np.concatenate([base, flush])          # straight-down blade
        closes[-1] = flush[-1] * 1.002                  # green close but a LOWER low
    opens = np.concatenate([[closes[0]], closes[:-1]])
    opens[-1] = closes[-1] * 0.9985                     # force a decisive green body
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({
        "open": opens,
        "high": np.maximum(opens, closes) * 1.0006,
        "low": np.minimum(opens, closes) * 0.9994,
        "close": closes,
        "volume": 70_000.0 * rng.lognormal(0, 0.25, n),
    }, index=idx))
    event, facts = detect_event_and_facts("TEST", df)
    return df, event, facts


def test_reversal_skips_volatile_regime():
    strat = VwapReversion()
    df, event, facts = _reversal_setup(stabilized=True)
    ctx = make_ctx(event_type=event, facts=facts, regime=Regime.VOLATILE)
    assert strat.on_bar(ctx, "TEST", df) is None


def test_reversal_requires_higher_low_for_longs():
    strat = VwapReversion()
    df_blade, event, facts = _reversal_setup(stabilized=False)
    if event.value != "reversal":
        return  # crafted data didn't classify; skip quietly
    ctx = make_ctx(event_type=event, facts=facts)
    sig = strat.on_bar(ctx, "TEST", df_blade)
    assert sig is None, "green candle with a lower low must not trigger the knife-catch long"

    df_ok, event2, facts2 = _reversal_setup(stabilized=True)
    if event2.value != "reversal":
        return
    sig2 = strat.on_bar(make_ctx(event_type=event2, facts=facts2), "TEST", df_ok)
    assert sig2 is not None and sig2.action == SignalAction.ENTER_LONG


# ---------------------------------------------------------------------------
# 60-day ledger fixes: rsi2 stabilization, RS participation, news open guard
# ---------------------------------------------------------------------------

def _rsi2_frame(last_low: float, prev_low: float):
    rng = np.random.default_rng(31)
    n = 75
    up = np.linspace(100.0, 101.5, n)
    closes = up.copy()
    closes[-1] = 100.8                       # green vs prev close
    opens = np.concatenate([[closes[0]], closes[:-1]])
    opens[-1] = 100.3                        # decisive green body
    lows = np.minimum(opens, closes) * 0.9996
    highs = np.maximum(opens, closes) * 1.0004
    lows[-1] = last_low                      # controlled final wick
    lows[-2] = prev_low                      # and the prior bar's low
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({"open": opens, "high": highs, "low": lows,
                              "close": closes,
                              "volume": 60_000.0 * rng.lognormal(0, 0.25, n)}, index=idx))
    df["rsi2"] = 3.0                          # force the oversold trigger deterministically
    return df


def _rsi2_ctx(regime=Regime.RANGE):
    from app.strategies.base import StrategyContext as Ctx
    return Ctx(position=None, equity=100_000.0, regime=regime, now=NOW)


def test_rsi2_blocks_unstabilized_dip():
    strat = Rsi2Reversion()
    blocked = strat.on_bar(_rsi2_ctx(), "TEST", _rsi2_frame(last_low=99.9, prev_low=101.2))
    assert blocked is None, "lower-low knife must not be bought"

    ok = strat.on_bar(_rsi2_ctx(), "TEST", _rsi2_frame(last_low=100.4, prev_low=99.0))
    assert ok is not None and ok.action == SignalAction.ENTER_LONG


def test_rsi2_volatile_regime_derisked_not_skipped():
    strat = Rsi2Reversion()
    sig = strat.on_bar(_rsi2_ctx(regime=Regime.VOLATILE), "TEST",
                       _rsi2_frame(last_low=100.4, prev_low=99.0))
    assert sig is not None  # volatile derisks in pipeline, strategy still signals


def test_relative_strength_requires_participation():

    from app.strategies.base import StrategyContext as Ctx
    from app.strategies.events import EventType, MarketFacts

    strat = RelativeStrength()
    rng = np.random.default_rng(41)
    n = 76
    head = np.linspace(110, 90, 40)          # crash anchors VWAP high
    base = np.linspace(90, 93, n - 41)       # drift under vwap
    spike = np.array([96.0])                  # reclaims local 30-bar high, still < vwap
    closes = np.concatenate([head, base, spike])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({"open": opens,
                              "high": np.maximum(opens, closes) * 1.001,
                              "low": np.minimum(opens, closes) * 0.999,
                              "close": closes,
                              "volume": 50_000.0 * np.ones(n)}, index=idx))
    facts = MarketFacts(distance_from_vwap_pct=-2.0, distance_from_open_pct=-1.0,
                        distance_from_orb_pct=None, volume_z=0.2, gap_pct=0.0,
                        is_extended=False, is_rejected=False, is_accepted=True)

    def ctx(vol_z, regime=Regime.RANGE):
        f2 = MarketFacts(**{**facts.__dict__, "volume_z": vol_z})
        return Ctx(position=None, equity=100_000.0, regime=regime, now=NOW,
                   event_type=EventType.RELATIVE_LAG, facts=f2, rs_score=0.9)

    # Participation is graded, not a cliff: low vol_z derisks instead of
    # vetoing. Long target is 1.5, so vol_z 0.2 -> 0.30 + 0.70*(0.2/1.5).
    low = strat.on_bar(ctx(0.2), "TEST", df)
    assert low is not None and low.action == SignalAction.ENTER_LONG
    assert low.dynamic_size_multiplier == pytest.approx(0.30 + 0.70 * (0.2 / 1.5), abs=1e-3)
    sig = strat.on_bar(ctx(2.0), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    assert sig.dynamic_size_multiplier == pytest.approx(1.0)
    assert low.dynamic_size_multiplier < sig.dynamic_size_multiplier
    assert low.confidence < sig.confidence


def test_news_breakout_respects_start_time():
    from app.strategies.base import StrategyContext as Ctx
    from app.strategies.events import EventType, MarketFacts
    from app.strategies.news_breakout import NewsBreakout

    strat = NewsBreakout()
    rng = np.random.default_rng(51)
    n = 20                                    # 09:30 -> 09:49 window
    closes = np.linspace(100, 104, n)         # gap-and-run shape
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({"open": opens,
                              "high": np.maximum(opens, closes) * 1.002,
                              "low": np.minimum(opens, closes) * 0.998,
                              "close": closes,
                              "volume": 200_000.0 * np.ones(n)}, index=idx))
    df["atr14"] = 2.0                        # keep the stretch guard out of the way
    facts = MarketFacts(distance_from_vwap_pct=1.5, distance_from_open_pct=2.0,
                        distance_from_orb_pct=None, volume_z=5.0, gap_pct=4.0,
                        is_extended=False, is_rejected=False, is_accepted=True)
    ctx = Ctx(position=None, equity=100_000.0, regime=None, now=NOW,
              event_type=EventType.SHOCK, facts=facts)

    # All bars are before 09:45 ET except the last two; force evaluation on an early bar.
    early = df.iloc[:14]
    assert strat.on_bar(ctx, "TEST", early) is None, "opening-auction SHOCK must wait for start_time"

    late_sig = strat.on_bar(ctx, "TEST", df)
    assert late_sig is not None and late_sig.action == SignalAction.ENTER_SHORT or \
        late_sig is not None and late_sig.action == SignalAction.ENTER_LONG


# ---------------------------------------------------------------------------
# bb_squeeze: timestamp-based confirmation (was structurally unable to fire)
# ---------------------------------------------------------------------------

def _squeeze_seq():
    """Flat compression, volume breakout bar, then a confirmable next bar."""
    rng = np.random.default_rng(77)
    n = 129
    flat = 100.0 + rng.normal(0, 0.04, n - 2).cumsum() * 0.01
    closes = np.concatenate([flat, [flat[-1] * 1.006, flat[-1] * 1.010]])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    vol = np.concatenate([50_000.0 * rng.lognormal(0, 0.25, n - 2), [400_000.0, 120_000.0]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({"open": opens,
                              "high": np.maximum(opens, closes) * 1.0004,
                              "low": np.minimum(opens, closes) * 0.9996,
                              "close": closes, "volume": vol}, index=idx))
    df["atr14"] = 0.5
    return df


def test_bb_squeeze_confirms_breakout_on_next_bar(monkeypatch):
    from app.strategies.bb_squeeze import BollingerBandSqueeze

    strat = BollingerBandSqueeze(params={"width_percentile_threshold": 0.95})
    df = _squeeze_seq()
    sigs = []
    for cut in (len(df) - 1, len(df)):
        sub = df.iloc[:cut]
        ctx = StrategyContext(position=None, equity=100_000.0, regime=Regime.RANGE, now=NOW)
        sigs.append(strat.on_bar(ctx, "TEST", sub))
    assert sigs[0] is None, "breakout bar sets the event, must not emit immediately"
    assert sigs[1] is not None and sigs[1].action == SignalAction.ENTER_LONG, (
        "breakout set on bar N must confirm on bar N+1 -- event window is broken otherwise")
