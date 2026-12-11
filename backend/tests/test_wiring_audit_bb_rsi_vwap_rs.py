"""Wiring audit regressions: bb_squeeze / rsi2_reversion / vwap_reversion /
relative_strength live path.

Context: Dec 11 live (519b017) rsi2 emitted zero signals all session
(0 mentions in alphadesk.log), bb shadow 22 @ -0.019R, vwap shadow
2 @ -1.000R; benchmarks rsi2 zero trades, vwap PF 0.11-0.13 with avg
loss 6-10x avg win, bb many tiny legs. Each test pins a defect found
in the end-to-end audit (signals, params, sizing inputs, exits,
scale-out accounting, NaN/missing data).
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
from app.strategies.events import EventType, MarketFacts
from app.strategies.relative_strength import RelativeStrength
from app.strategies.reversal import VwapReversion
from app.strategies.rsi_reversion import Rsi2Reversion

ET = ZoneInfo("America/New_York")
DAY = "2026-01-06"


def _ctx(now=None, regime=Regime.RANGE, position=None, **kw):
    return StrategyContext(
        position=position, equity=100_000.0, regime=regime,
        now=now or datetime(2026, 1, 6, 11, 0, tzinfo=ET), **kw)


def _facts(**kw):
    base = dict(distance_from_vwap_pct=0.0, distance_from_open_pct=0.0,
                distance_from_orb_pct=0.0, volume_z=2.0, gap_pct=0.0,
                is_extended=False, is_rejected=False, is_accepted=True)
    base.update(kw)
    return MarketFacts(**base)


# ---------------------------------------------------------------------------
# bb_squeeze
# ---------------------------------------------------------------------------

def _bb_frame(last=None, n=40, start="10:00"):
    idx = pd.date_range(pd.Timestamp(f"{DAY} {start}", tz=ET), periods=n, freq="1min")
    df = pd.DataFrame({
        "open": [100.0] * n, "high": [100.6] * n, "low": [99.4] * n,
        "close": [100.0] * n, "volume": [50_000.0] * n,
        "bb_upper": [101.0] * n, "bb_lower": [99.0] * n, "bb_mid": [100.0] * n,
        "bb_width": list(np.linspace(0.01, 0.05, n)),
        "vol_z": [2.0] * n, "atr14": [1.0] * n, "vwap": [100.5] * n,
        "ema20": [101.0] * n,
    }, index=idx)
    for k, v in (last or {}).items():
        df.iloc[-1, df.columns.get_loc(k)] = v
    return df


def _bb_seeded(df, strat=None):
    strat = strat or BollingerBandSqueeze()
    strat._set_event("TEST", "long", df.index[-2], None)
    return strat.on_bar(_ctx(df.index[-1].to_pydatetime()), "TEST", df)


def test_bb_nan_close_and_inf_atr_emit_no_signal():
    # NaN close / inf ATR previously emitted ENTER_LONG with NaN/inf
    # stop+target (NaN comparisons are False, so every guard passed).
    assert _bb_seeded(_bb_frame({"close": np.nan})) is None
    assert _bb_seeded(_bb_frame({"close": 101.2, "atr14": np.inf})) is None


def test_bb_nan_vwap_fails_closed():
    # Comment promised fail-closed on missing VWAP; `nan <= 0` is False,
    # so it traded at a stretch derisk instead.
    assert _bb_seeded(_bb_frame({"close": 101.2, "vwap": np.nan})) is None


def test_bb_confirmation_bar_recross_does_not_reset_event_clock():
    # Confirmation bar itself re-crosses the moved band during a squeeze:
    # _set_event used to overwrite the pending event, resetting elapsed
    # to 0 and losing the confirmation.
    df = _bb_frame({"open": 101.0, "close": 101.3})
    df["bb_width"] = list(np.linspace(0.05, 0.01, len(df)))  # squeeze now
    df.iloc[-2, df.columns.get_loc("close")] = 100.5
    sig = _bb_seeded(df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def test_bb_fade_count_once_per_bar():
    # Re-evaluating the same closed bar must not manufacture the second
    # confirming fade bar.
    df = _bb_frame({"close": 98.0, "vwap": 100.0})
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                   market_price=98.0, strategy="bb_squeeze", initial_qty=10,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    strat = BollingerBandSqueeze()
    now = df.index[-1].to_pydatetime()
    assert strat.on_bar(_ctx(now, position=pos), "TEST", df) is None
    assert strat.on_bar(_ctx(now, position=pos), "TEST", df) is None
    # A genuinely new bar below VWAP-0.5ATR is the second confirmation.
    df2 = _bb_frame({"close": 98.0, "vwap": 100.0}, start="10:01")
    sig = strat.on_bar(_ctx(df2.index[-1].to_pydatetime(), position=pos),
                       "TEST", df2)
    assert sig is not None and sig.action == SignalAction.EXIT


# ---------------------------------------------------------------------------
# rsi2_reversion
# ---------------------------------------------------------------------------

def _rsi_frame(close=100.0, rsi2=3.0, prev_rsi2=None, atr=1.0, vwap=99.95,
               ema20=100.5, ema50=(98.0, 99.0), end="11:00", red=False, n=75):
    idx = pd.date_range(end=pd.Timestamp(f"{DAY} {end}", tz=ET),
                        periods=n, freq="1min")
    df = pd.DataFrame({
        "open": [close - 0.1] * n, "high": [close + 0.05] * n,
        "low": [close - 0.05] * n, "close": [close] * n,
        "volume": [100_000.0] * n, "vwap": [vwap] * n,
        "ema20": [ema20] * n, "ema50": np.linspace(ema50[0], ema50[1], n),
        "atr14": [atr] * n, "rsi2": [rsi2] * n, "vol_z": [0.0] * n,
    }, index=idx)
    if prev_rsi2 is not None:
        df.iloc[-2, df.columns.get_loc("rsi2")] = prev_rsi2
    if red:
        df.iloc[-1, df.columns.get_loc("open")] = close + 0.1
        df.iloc[-1, df.columns.get_loc("high")] = close + 0.15
        df.iloc[-2, df.columns.get_loc("high")] = close + 0.3
    else:
        df.iloc[-2, df.columns.get_loc("low")] = close - 0.3
    return df


def test_rsi2_prev_bar_extreme_plus_green_confirmation_enters():
    # Zero-signal wiring: RSI(2)<=5 + green + higher-low on the SAME bar
    # is near-impossible (a green close lifts Wilder RSI(2) far above 5).
    # Prior-bar extreme + this bar's green reversal must enter.
    df = _rsi_frame(rsi2=38.0, prev_rsi2=3.0)
    sig = Rsi2Reversion().on_bar(_ctx(), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
    # No extreme on either bar -> still no signal (not a loosened ban).
    df2 = _rsi_frame(rsi2=38.0, prev_rsi2=20.0)
    assert Rsi2Reversion().on_bar(_ctx(), "TEST", df2) is None


def test_rsi2_short_probe_prev_bar_spike_plus_red_confirmation():
    df = _rsi_frame(rsi2=62.0, prev_rsi2=97.0, vwap=100.05, ema20=99.5,
                    ema50=(102.0, 101.0), red=True)
    sig = Rsi2Reversion().on_bar(_ctx(), "TEST", df)
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT
    assert sig.dynamic_size_multiplier == pytest.approx(0.40)


def test_rsi2_suppressed_scale_out_reemits_not_full_exit():
    # Engine suppresses SCALE_OUT_HALF below +1R peak; harvest unlocks at
    # +0.5R. Attempted-but-unfilled scale must re-emit, not convert to a
    # full EXIT capping winners at ~0.5R.
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                   market_price=101.0, strategy="rsi2_reversion",
                   stop_loss=98.0, initial_qty=10, initial_risk=2.0)
    strat = Rsi2Reversion()
    df = _rsi_frame(close=101.0, rsi2=72.0)
    first = strat.on_bar(_ctx(position=pos), "TEST", df)
    second = strat.on_bar(_ctx(position=pos), "TEST", df)  # qty unreduced
    assert first.action == SignalAction.SCALE_OUT_HALF
    assert second.action == SignalAction.SCALE_OUT_HALF


def test_rsi2_position_management_survives_short_frame_and_nan():
    # len<70 / NaN indicator used to suppress even the EOD exit.
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                   market_price=101.0, strategy="rsi2_reversion",
                   stop_loss=98.0, initial_qty=10, initial_risk=2.0)
    df = _rsi_frame(close=101.0, rsi2=np.nan, end="15:55", n=40)
    sig = Rsi2Reversion().on_bar(
        _ctx(datetime(2026, 1, 6, 15, 55, tzinfo=ET), position=pos),
        "TEST", df)
    assert sig is not None and sig.action == SignalAction.EXIT
    assert "End of day" in sig.reason


def test_rsi2_inf_atr_entry_no_signal():
    assert Rsi2Reversion().on_bar(_ctx(), "TEST",
                                  _rsi_frame(atr=np.inf)) is None


# ---------------------------------------------------------------------------
# vwap_reversion
# ---------------------------------------------------------------------------

def _vwap_frame(close=97.0, vwap=100.0, n=40, end="11:00", **cols):
    idx = pd.date_range(end=pd.Timestamp(f"{DAY} {end}", tz=ET),
                        periods=n, freq="1min")
    # Long fade shape: green bar, lower wick, stabilized.
    df = pd.DataFrame({
        "open": [close - 0.2] * n, "high": [close + 0.1] * n,
        "low": [close - 0.5] * n, "close": [close] * n,
        "volume": [100_000.0] * n, "vwap": [vwap] * n,
        "atr14": [1.0] * n, "vol_z": [0.0] * n,
        "ema9": [close] * n, "ema20": [close] * n, "ema50": [close] * n,
        "rsi2": [10.0] * n, "er20": [0.1] * n,
        "vwap_dist_pct": [(close / vwap - 1.0) * 100.0] * n,
    }, index=idx)
    df.iloc[-2, df.columns.get_loc("low")] = close - 0.6  # higher low
    for k, v in cols.items():
        df[k] = v
    return df


def _vwap_sig(df, strat=None, facts=None):
    strat = strat or VwapReversion()
    return strat.on_bar(
        _ctx(event_type=EventType.REVERSAL, facts=facts or _facts()),
        "TEST", df)


def test_vwap_missing_vwap_column_no_fabricated_scale_out():
    # vwap defaulted to close -> hit_vwap trivially true on raw frames.
    df = _vwap_frame(close=100.0).drop(columns=["vwap"])
    pos = Position(symbol="TEST", qty=10, avg_entry_price=99.9,
                   market_price=100.0, strategy="vwap_reversion",
                   stop_loss=98.0, initial_qty=10)
    assert VwapReversion().on_bar(_ctx(position=pos), "TEST", df) is None


def test_vwap_suppressed_scale_out_reemits_until_banked():
    df = _vwap_frame(close=100.0, vwap=100.0)
    # Gain 0.5 vs 1.5 risk = +0.33R: below the engine's +1R scale gate,
    # so the first attempt is suppressed and must be re-emitted.
    pos = Position(symbol="TEST", qty=10, avg_entry_price=99.5,
                   market_price=100.0, strategy="vwap_reversion",
                   stop_loss=98.0, initial_qty=10)
    strat = VwapReversion()
    first = strat.on_bar(_ctx(position=pos), "TEST", df)
    second = strat.on_bar(_ctx(position=pos), "TEST", df)  # unfilled
    assert first.action == SignalAction.SCALE_OUT_HALF
    assert second.action == SignalAction.SCALE_OUT_HALF
    # Once banked (qty halved), no second scale-out.
    pos2 = Position(symbol="TEST", qty=5, avg_entry_price=99.0,
                    market_price=100.0, strategy="vwap_reversion",
                    stop_loss=98.0, initial_qty=10, partial_exit_hit=True)
    assert strat.on_bar(_ctx(position=pos2), "TEST", df) is None


def test_vwap_entry_cutoff_alias_reaches_live():
    # Payload setting only entry_cutoff_time was ignored (end_time
    # default shadowed it via `or`).
    strat = VwapReversion(params={"entry_cutoff_time": "10:30"})
    assert _vwap_sig(_vwap_frame(end="11:00"), strat=strat) is None
    assert _vwap_sig(_vwap_frame(end="10:15")) is not None


def test_vwap_stale_facts_sign_does_not_pick_wrong_side():
    # Facts claim +3% (short fade) while frame is 3 ATR below VWAP:
    # direction must come from the frame.
    sig = _vwap_sig(_vwap_frame(close=97.0),
                    facts=_facts(distance_from_vwap_pct=3.0))
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def test_vwap_missing_atr_column_no_fabricated_stop():
    df = _vwap_frame().drop(columns=["atr14"])
    assert _vwap_sig(df) is None


def test_vwap_quant_zscore_session_scoped():
    # Prior session at -10% dist, today flat at -3%: raw rolling-60
    # manufactured a huge |z| from the session reset. Session-scoped
    # z of a flat today series is undefined -> no quant setup, and with
    # no REVERSAL event there is no signal.
    prev = _vwap_frame(close=90.0, n=40, end="15:59")
    prev.index = pd.date_range(end=pd.Timestamp("2026-01-05 15:59", tz=ET),
                               periods=40, freq="1min")
    today = _vwap_frame(close=97.0, n=40, end="10:09")
    df = pd.concat([prev, today])
    sig = VwapReversion().on_bar(_ctx(event_type=EventType.NONE,
                                      facts=_facts()), "TEST", df)
    assert sig is None


# ---------------------------------------------------------------------------
# relative_strength
# ---------------------------------------------------------------------------

def _rs_frame(close=100.6, vwap=100.0, n=40, end="11:00", local_high=100.5):
    idx = pd.date_range(end=pd.Timestamp(f"{DAY} {end}", tz=ET),
                        periods=n, freq="1min")
    df = pd.DataFrame({
        "open": [100.0] * n, "high": [local_high] * n,
        "low": [99.5] * n, "close": [100.0] * n,
        "volume": [100_000.0] * n, "vwap": [vwap] * n,
        "atr14": [1.0] * n, "vol_z": [2.0] * n,
    }, index=idx)
    df.iloc[-1, df.columns.get_loc("close")] = close
    df.iloc[-1, df.columns.get_loc("high")] = close + 0.1
    return df


def _rs_sig(df, strat=None, rs=0.92):
    strat = strat or RelativeStrength()
    return strat.on_bar(
        _ctx(event_type=EventType.RELATIVE_LAG, facts=_facts(), rs_score=rs),
        "TEST", df)


def test_rs_vol_target_param_precedence():
    # Tuning generic vol_z_min down (self-tune registry key) or the side
    # key below the generic default must reach the derisk curve.
    assert RelativeStrength(params={"vol_z_min": 0.25})._vol_target(True) == 0.25
    assert RelativeStrength(
        params={"long_vol_z_min": 0.5})._vol_target(True) == 0.5
    # Defaults unchanged: long 1.5 / short 1.0.
    assert RelativeStrength()._vol_target(True) == 1.5
    assert RelativeStrength()._vol_target(False) == 1.0
    # Full-dict payload at defaults does not shadow a tuned generic.
    full = dict(RelativeStrength.default_params)
    full["vol_z_min"] = 0.5
    assert RelativeStrength(params=full)._vol_target(True) == 0.5


def test_rs_entry_cutoff_alias_reaches_live():
    strat = RelativeStrength(params={"entry_cutoff_time": "10:30"})
    assert _rs_sig(_rs_frame(end="11:00"), strat=strat) is None
    assert _rs_sig(_rs_frame(end="11:00")) is not None


def test_rs_missing_atr_or_vwap_no_fabricated_stop():
    assert _rs_sig(_rs_frame().drop(columns=["atr14"])) is None
    assert _rs_sig(_rs_frame().drop(columns=["vwap"])) is None


def test_rs_decay_scale_out_reemits_until_banked():
    df = _rs_frame()
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100.0,
                   market_price=100.6, strategy="relative_strength",
                   stop_loss=98.75, initial_qty=10,
                   opened_at=datetime(2026, 1, 6, 10, 30, tzinfo=ET))
    strat = RelativeStrength()
    ctx = _ctx(position=pos, rs_score=0.40)  # decayed through 0.5
    first = strat.on_bar(ctx, "TEST", df)
    second = strat.on_bar(ctx, "TEST", df)  # suppressed/unfilled
    assert first.action == SignalAction.SCALE_OUT_HALF
    assert second.action == SignalAction.SCALE_OUT_HALF
    pos2 = Position(symbol="TEST", qty=5, avg_entry_price=100.0,
                    market_price=100.6, strategy="relative_strength",
                    stop_loss=98.75, initial_qty=10, partial_exit_hit=True,
                    opened_at=datetime(2026, 1, 6, 10, 30, tzinfo=ET))
    assert strat.on_bar(_ctx(position=pos2, rs_score=0.40),
                        "TEST", df) is None


def test_rs_local_range_session_scoped():
    # Yesterday's 110 high must not define today's local breakout level
    # when today has enough RTH bars.
    prev = _rs_frame(close=100.0, n=40, end="15:59", local_high=110.0)
    prev.index = pd.date_range(end=pd.Timestamp("2026-01-05 15:59", tz=ET),
                               periods=40, freq="1min")
    today = _rs_frame(end="10:39")  # 40 RTH bars today, local high 100.5
    df = pd.concat([prev, today])
    sig = _rs_sig(df)
    assert sig is not None and sig.action == SignalAction.ENTER_LONG
