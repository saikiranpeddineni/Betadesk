"""Regression tests: backtest-vs-live parity bugs found 2026-12-11.

Sai's backtest returns dropped vs old benchmarks. Most of that is
intended honesty/derisking, but these replay-only penalties were bugs:
margin off in replay broker, Gemini degraded cap on every replay trade,
expectancy decay on the real wall clock, shadow outcomes full-weight
with run-date timestamps, geometry derisk squared, sizing product
collapsing below the stated floor, DAY market orders expiring before
their next-open fill bar.
"""
from __future__ import annotations

import inspect
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.core.domain import OrderRequest, OrderSide, OrderStatus, Signal, SignalAction
from app.core.expectancy import ExpectancyTracker
from app.core.participation import ShadowBook

ET = ZoneInfo("America/New_York")


def _bar(o, h, low, c):
    return pd.Series({"open": o, "high": h, "low": low, "close": c, "volume": 10_000})


async def test_replay_broker_margin_allows_short_beyond_long_gross():
    # Backtest constructor now passes allow_margin=True (live parity).
    src = inspect.getsource(__import__("app.backtest.engine", fromlist=["x"]))
    assert "allow_margin=True" in src
    b = PaperBroker(starting_cash=100_000, slippage_bps=0.0,
                    fill_market_on="next_open", allow_margin=True)
    ts = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)
    b.set_time(ts)
    b.update_price("AAPL", 100.0, ts)
    b.update_price("TSLA", 100.0, ts)
    long_order = await b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=800))
    b.process_bar("AAPL", _bar(100, 101, 99, 100), ts + timedelta(minutes=1))
    assert long_order.status == OrderStatus.FILLED  # $80k long
    short_order = await b.submit(OrderRequest(symbol="TSLA", side=OrderSide.SELL, qty=500))
    b.process_bar("TSLA", _bar(100, 101, 99, 100), ts + timedelta(minutes=2))
    # $50k short on top of $80k long: margin account accepts, 1x gross rejects.
    assert short_order.status == OrderStatus.FILLED


async def test_day_market_order_survives_to_next_open_fill_bar():
    b = PaperBroker(starting_cash=100_000, slippage_bps=0.0,
                    fill_market_on="next_open", allow_margin=True)
    submit_ts = datetime(2026, 1, 6, 15, 59, tzinfo=ET)  # 15:59 ET
    b.set_time(submit_ts)
    b.update_price("AAPL", 100.0, submit_ts)
    order = await b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10))
    b.process_bar("AAPL", _bar(100, 101, 99, 100),
                  datetime(2026, 1, 6, 16, 0, tzinfo=ET))
    assert order.status == OrderStatus.FILLED


def test_expectancy_multiplier_uses_replay_now_not_wall_clock():
    tracker = ExpectancyTracker()
    entry = datetime(2026, 1, 5, 10, 30, tzinfo=ET)  # Monday
    for _ in range(25):
        tracker.record("orb", True, 1.0, entry_at=entry, symbol="AAPL",
                       now=entry)
    mult = tracker.multiplier("orb", True, time(10, 30), weekday=0,
                              symbol="AAPL", now=entry + timedelta(days=1))
    # With correct replay clock, 25 wins overcome the negative prior.
    assert mult > 1.0


def test_shadow_resolve_passes_context_and_entry_time():
    seen = {}

    def on_resolve(strategy, is_long, r, symbol=None, entry_time=None):
        seen.update(strategy=strategy, is_long=is_long, r=r,
                    symbol=symbol, entry_time=entry_time)

    book = ShadowBook(on_resolve=on_resolve)
    entry_ts = datetime(2026, 1, 5, 10, 30, tzinfo=ET)
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG,
                 confidence=0.7, strategy="orb", reason="t",
                 price=100.0, stop_loss=99.0, take_profit=102.0)
    book.record(sig, "momentum", "lost conflict", now=entry_ts)
    book.update("AAPL", 102.0)
    assert seen["symbol"] == "AAPL"
    assert seen["entry_time"] == entry_ts
    assert seen["r"] == pytest.approx(1.9)  # net of shadow cost


async def test_replay_deterministic_council_not_degraded_capped():
    from app.ai.gemini_agent import GeminiAgentCouncil
    from tests.conftest import make_bars
    from app.indicators.ta import enrich

    bars = enrich(make_bars(120, price=100.0, drift=0.002))
    price = float(bars["close"].iloc[-1])
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG,
                 confidence=0.9, strategy="orb", reason="t",
                 price=price, stop_loss=price - 2.0, take_profit=price + 4.0)
    council = GeminiAgentCouncil(api_key="", enabled=True)
    council.replay_deterministic = True
    dec = await council.evaluate_entry(sig, "AAPL", bars)
    assert "fallback" not in dec.reason
    # Same setup without the replay flag takes the degraded path.
    live = GeminiAgentCouncil(api_key="", enabled=True)
    dec_live = await live.evaluate_entry(sig, "AAPL", bars)
    assert "fallback" in dec_live.reason


def test_selection_tightens_beyond_nominal_daily_trades(risk_config, open_clock):
    from app.indicators.ta import enrich
    from app.risk.manager import AccountContext, RiskManager
    from tests.conftest import MID_SESSION, make_bars

    risk_config.max_daily_trades = 60
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["orb"] = 5  # not a probe slot
    bars = enrich(make_bars(120, price=100.0))
    price = float(bars["close"].iloc[-1])
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.7,
                 strategy="orb", reason="t", price=price, stop_loss=price - 2.0)
    ctx = AccountContext(equity=100_000, cash=100_000, positions=[],
                         day_pnl=0.0, session_start_equity=100_000,
                         peak_equity=100_000, day_trades_today=191,
                         is_paper=True)
    decision = rm.evaluate_entry(sig, ctx, bars, now=MID_SESSION)
    assert not decision.approved
    assert "selection:" in decision.reason


def test_replay_clock_now_is_datetime_attribute_not_callable():
    """Regression: shadow resolve in replay called engine.clock.now() —
    ReplayClock.now is a datetime attribute, so every shadow resolution
    raised "'datetime.datetime' object is not callable" (caught and
    logged as 'shadow observe failed', silently dropping shadow learning
    in backtests)."""
    from app.backtest.engine import ReplayClock

    clock = ReplayClock()
    assert isinstance(clock.now, datetime)
    tracker = ExpectancyTracker()
    tracker.record("orb", True, 1.0, entry_at=clock.now, symbol="AAPL",
                   weight=0.5, now=clock.now)
