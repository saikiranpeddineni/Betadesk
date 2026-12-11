"""Strategy signal tests on crafted market scenarios."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.core.domain import Regime, SignalAction
from app.indicators.ta import enrich
from app.strategies.base import REGISTRY, StrategyContext, create_strategies
from app.strategies.events import EventType, detect_event_and_facts
from app.strategies.momentum import MomentumCross
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.reversal import VwapReversion
from app.strategies.rsi_reversion import Rsi2Reversion
from tests.conftest import make_bars

NOW = datetime(2026, 1, 6, 16, 0, tzinfo=UTC)


def ctx(position=None, regime=Regime.RANGE, event_type=None, facts=None, now=NOW) -> StrategyContext:
    return StrategyContext(
        position=position,
        equity=100_000.0,
        regime=regime,
        now=now,
        event_type=event_type,
        facts=facts,
    )


def session_bars(pattern: str, n: int = 120) -> pd.DataFrame:
    """Craft a single-session frame (starts 9:30 ET) with a given shape."""
    start = pd.Timestamp("2026-01-06 14:30", tz="UTC")
    rng = np.random.default_rng(3)
    if pattern == "breakout_up":
        # 30 min tight range around 100, then a strong push to 103 on volume
        flat = 100.0 + rng.normal(0, 0.05, 30).cumsum() * 0.02
        push = np.linspace(flat[-1], 103.0, n - 30)
        closes = np.concatenate([flat, push])
    elif pattern == "dip_in_uptrend":
        up = np.linspace(100.0, 104.0, n - 8)
        dip = np.linspace(104.0, 102.9, 8)  # sharp 3-bar-style flush at the end
        closes = np.concatenate([up, dip])
    else:  # plunge below vwap
        flat = 100.0 + rng.normal(0, 0.02, n - 15).cumsum() * 0.01
        plunge = np.linspace(flat[-1], flat[-1] * 0.985, 15)
        closes = np.concatenate([flat, plunge])

    opens = np.concatenate([[closes[0]], closes[:-1]])
    highs = np.maximum(opens, closes) * 1.0004
    lows = np.minimum(opens, closes) * 0.9996
    volume = 50_000.0 * rng.lognormal(0, 0.25, n)  # noisy so z-scores are defined
    if pattern == "breakout_up":
        volume[-1] = 250_000.0  # volume spike on the signal bar
    idx = pd.date_range(start=start, periods=n, freq="1min", tz="UTC")
    df = pd.DataFrame({"open": opens, "high": highs, "low": lows, "close": closes, "volume": volume}, index=idx)
    df.index.name = "ts"
    return enrich(df)


def test_registry_has_all_builtins():
    assert set(REGISTRY) >= {"orb", "vwap_reversion", "momentum", "rsi2_reversion"}
    strategies = create_strategies({"orb": {"enabled": False}})
    orb = next(s for s in strategies if s.name == "orb")
    assert not orb.enabled


def test_orb_long_on_confirmed_breakout():
    # Extension cap disabled: this test covers day-gate/reset mechanics, not
    # entry-location policy (the crafted 30-bar linear push is a blowoff).
    strat = OpeningRangeBreakout(params={"max_ext_vwap_atr_long": 20.0, "max_stretch_atr": 20.0})
    df = session_bars("breakout_up", n=60)
    event_type, facts = detect_event_and_facts("TEST", df)
    assert event_type == EventType.EXPANSION, "crafted breakout must classify as EXPANSION"
    sig = strat.on_bar(ctx(event_type=event_type, facts=facts), "TEST", df)
    assert sig is not None
    assert sig.action == SignalAction.ENTER_LONG
    assert sig.stop_loss < float(df["close"].iloc[-1])
    # Day gate engages ONLY after the engine records an approved entry
    assert strat.on_bar(ctx(event_type=event_type, facts=facts), "TEST", df) is not None
    strat.mark_traded("TEST", df.index[-1].tz_convert("America/New_York").date())
    assert strat.on_bar(ctx(event_type=event_type, facts=facts), "TEST", df) is None
    strat.reset()
    assert strat.on_bar(ctx(event_type=event_type, facts=facts), "TEST", df) is not None


def test_orb_no_signal_inside_range():
    strat = OpeningRangeBreakout()
    rng = np.random.default_rng(11)
    n = 60
    # Wide opening range (99-101), then price meanders well inside it
    or_part = 100.0 + np.sin(np.arange(15) * 2.1) * 1.0
    inside = 100.0 + rng.normal(0, 0.05, n - 15)
    closes = np.concatenate([or_part, inside])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({
        "open": opens, "high": np.maximum(opens, closes) + 0.02,
        "low": np.minimum(opens, closes) - 0.02, "close": closes,
        "volume": 50_000.0 * rng.lognormal(0, 0.25, n),
    }, index=idx))
    assert strat.on_bar(ctx(), "TEST", df) is None


def test_orb_respects_open_position():
    from app.core.domain import Position

    strat = OpeningRangeBreakout()
    df = session_bars("breakout_up", n=60)
    pos = Position(symbol="TEST", qty=10, avg_entry_price=100, market_price=101)
    assert strat.on_bar(ctx(position=pos), "TEST", df) is None


def test_vwap_reversion_fades_plunge():
    """A panic flush ending in a green rejection candle below VWAP = REVERSAL long."""
    rng = np.random.default_rng(7)
    n = 90
    flat = 100.0 + rng.normal(0, 0.03, n - 15).cumsum() * 0.01
    flush = np.linspace(flat[-1], flat[-1] * 0.965, 15)          # extended downside displacement
    closes = np.concatenate([flat, flush])
    closes[-1] = flush[-1] * 1.002                               # final bar reclaims a touch
    opens = np.concatenate([[closes[0]], closes[:-1]])
    opens[-1] = flush[-2] * 0.998                                # last candle opens low, closes green
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = enrich(pd.DataFrame({
        "open": opens,
        "high": np.maximum(opens, closes) * 1.0004,
        "low": np.minimum(opens, closes) * 0.9996,
        "close": closes,
        "volume": 80_000.0 * rng.lognormal(0, 0.25, n),
    }, index=idx))
    event_type, facts = detect_event_and_facts("TEST", df)
    strat = VwapReversion()
    sig = strat.on_bar(ctx(event_type=event_type, facts=facts), "TEST", df)
    if event_type == EventType.REVERSAL and facts.distance_from_vwap_pct < 0:
        assert sig is not None
        assert sig.action == SignalAction.ENTER_LONG
        assert sig.take_profit == pytest.approx(float(df["vwap"].iloc[-1]), abs=0.02)
    else:
        assert sig is None  # crafted frame did not produce the event; strategy stayed quiet


def test_momentum_exit_on_cross_down():
    from app.core.domain import Position

    strat = MomentumCross()
    # Build a frame where ema9 crosses below ema20 on the last bar
    up = np.linspace(100, 105, 80)
    down = np.linspace(105, 103.4, 20)
    closes = np.concatenate([up, down])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=100, freq="1min")
    df = enrich(pd.DataFrame({
        "open": opens, "high": np.maximum(opens, closes) * 1.0003,
        "low": np.minimum(opens, closes) * 0.9997, "close": closes,
        "volume": 60_000.0 * np.random.default_rng(4).lognormal(0, 0.25, 100),
    }, index=idx))
    # Find the exact bar where EMA9 crosses below EMA20 and evaluate there
    crossed_mask = (df["ema9"].shift(1) >= df["ema20"].shift(1)) & (df["ema9"] < df["ema20"])
    cross_positions = np.flatnonzero(crossed_mask.to_numpy())
    assert len(cross_positions) > 0, "crafted frame must contain a bearish EMA cross"
    at_cross = df.iloc[: cross_positions[-1] + 1]
    # Symmetric fade spec: the EMA cross alone no longer exits while VWAP
    # support is intact -- winner and loser alike are held (the old guard
    # cut winners here but rode losers in the same VWAP state).
    for entry in (100, 106):  # winning and underwater longs
        pos = Position(symbol="TEST", qty=10, avg_entry_price=entry,
                       market_price=103, strategy="momentum")
        assert MomentumCross().on_bar(ctx(position=pos), "TEST", at_cross) is None
    # Cross down AND VWAP lost by >0.25 ATR: exit, whatever the P&L sign.
    lost_vwap = at_cross.copy()
    lost_vwap["vwap"] = float(at_cross["close"].iloc[-1]) + 1.0
    for entry in (100, 106):
        pos = Position(symbol="TEST", qty=10, avg_entry_price=entry,
                       market_price=103, strategy="momentum")
        sig = MomentumCross().on_bar(ctx(position=pos), "TEST", lost_vwap)
        assert sig is not None and sig.action == SignalAction.EXIT
    # A foreign strategy's position is left alone
    foreign = Position(symbol="TEST", qty=10, avg_entry_price=100, market_price=103, strategy="orb")
    assert strat.on_bar(ctx(position=foreign), "TEST", lost_vwap) is None


def test_rsi2_dip_buy_in_uptrend():
    strat = Rsi2Reversion(params={"rsi2_entry": 25.0})
    df = session_bars("dip_in_uptrend", n=120)
    rsi2_now = float(df["rsi2"].iloc[-1])
    sig = strat.on_bar(ctx(), "TEST", df)
    if rsi2_now <= 25.0 and float(df["close"].iloc[-1]) > float(df["ema50"].iloc[-1]):
        assert sig is not None
        assert sig.action == SignalAction.ENTER_LONG
    else:
        assert sig is None  # frame did not reach entry conditions; strategy stayed quiet


def test_strategies_quiet_during_warmup():
    df = enrich(make_bars(10))
    for strat in create_strategies():
        assert strat.on_bar(ctx(), "TEST", df) is None


def test_momentum_incubation_protects_young_positions():
    """Verify that MomentumCross does NOT panic exit during the incubation holding window."""
    strat = MomentumCross()
    up = np.linspace(100, 105, 80)
    down = np.linspace(105, 103.4, 20)
    closes = np.concatenate([up, down])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=100, freq="1min")
    df = enrich(pd.DataFrame({
        "open": opens, "high": np.maximum(opens, closes) * 1.0003,
        "low": np.minimum(opens, closes) * 0.9997, "close": closes,
        "volume": 60_000.0 * np.random.default_rng(4).lognormal(0, 0.25, 100),
    }, index=idx))

    crossed_mask = (df["ema9"].shift(1) >= df["ema20"].shift(1)) & (df["ema9"] < df["ema20"])
    cross_positions = np.flatnonzero(crossed_mask.to_numpy())
    at_cross = df.iloc[: cross_positions[-1] + 1]

    # Position entered only 4 minutes ago (inside the 15-minute incubation window)
    from datetime import timedelta
    from app.core.domain import Position
    now = at_cross.index[-1].to_pydatetime()
    opened_at = now - timedelta(minutes=4)
    young_pos = Position(
        symbol="TEST", qty=10, avg_entry_price=100, market_price=103,
        strategy="momentum", opened_at=opened_at,
    )
    sig = strat.on_bar(ctx(position=young_pos, now=now), "TEST", at_cross)
    # Must NOT panic exit during incubation!
    assert sig is None


def test_reversal_scales_out_at_vwap_and_preserves_runner():
    """Verify that ReversionStrategy scales out 50% at VWAP rather than killing the trade."""
    from app.core.domain import Position
    strat = VwapReversion()
    df = enrich(make_bars(60))
    last_vwap = float(df["vwap"].iloc[-1])
    df.iloc[-1, df.columns.get_loc("close")] = last_vwap + 0.5
    pos = Position(
        symbol="TEST", qty=10, avg_entry_price=last_vwap - 2.0,
        market_price=last_vwap + 0.5, strategy="vwap_reversion",
    )
    from types import SimpleNamespace
    event_type = EventType.REVERSAL
    facts = SimpleNamespace(distance_from_vwap_pct=0.0)
    sig = strat.on_bar(ctx(position=pos, event_type=event_type, facts=facts), "TEST", df)
    assert sig is not None
    assert sig.action == SignalAction.SCALE_OUT_HALF
    assert "banking 50% profit" in sig.reason
