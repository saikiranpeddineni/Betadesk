"""Regression coverage for bounded initial exposure and full-size runners."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.brokers.alpaca import AlpacaBroker
from app.config import RiskConfig
from app.core.domain import Order, OrderRequest, OrderSide, OrderType, Position, Signal, SignalAction
from app.risk.manager import initial_risk_room
from tests.test_runner_management import NOW, _bar, _mk_engine
from tests.test_sweep_b_execution_safety import MID_SESSION, bars, ctx, make_rm


def test_selective_runners_keep_trend_partials():
    cfg = RiskConfig(defer_runner_partials=True, keep_trend_partials=True)
    assert cfg.defer_partials("orb")
    assert cfg.defer_partials("gap_and_go")
    assert not cfg.defer_partials("trend_pullback")
    assert not cfg.defer_partials("momentum")
    assert RiskConfig(defer_runner_partials=True).defer_partials("trend_pullback")
    assert not RiskConfig(keep_trend_partials=True).defer_partials("orb")


@pytest.mark.parametrize("long", [True, False])
def test_worst_fill_not_signal_price(long):
    frame = bars()
    price = float(frame.close.iloc[-1])
    signal = Signal(symbol="AAPL", strategy="orb", confidence=.8, price=price,
                    action=SignalAction.ENTER_LONG if long else SignalAction.ENTER_SHORT,
                    stop_loss=price + (-2 if long else 2))
    rm = make_rm(max_initial_position_usd=50, max_initial_portfolio_usd=1800,
                 defer_runner_partials=True)
    decision = rm.evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert decision.approved, decision.reason
    order = decision.order
    assert order.order_type == OrderType.LIMIT
    assert order.fixed_stop_budget
    assert order.scale_out_target is None
    assert 0 < order.qty * abs(order.limit_price - order.stop_loss) <= 50


def test_reserve_unfilled_shares_and_preserve_original_risk_after_trailing():
    cfg = RiskConfig(max_initial_position_usd=250, max_initial_portfolio_usd=1800)
    runner = Position(symbol="XYZ", qty=-800, avg_entry_price=100,
                      stop_loss=97, initial_risk=2, market_price=95)
    pending = Order(symbol="ABC", side=OrderSide.BUY, qty=100, filled_qty=30,
                    order_type=OrderType.LIMIT, limit_price=99, stop_loss=97)
    account = ctx(positions=[runner], pending_orders=[pending], pending_entry_symbols=["ABC"])
    assert initial_risk_room(account, cfg) == 60
    pending.limit_price = None
    assert initial_risk_room(account, cfg) == 0
    account.pending_orders = []
    assert initial_risk_room(account, cfg) == 0
    account.pending_entry_symbols = []
    runner.initial_risk = None
    assert initial_risk_room(account, cfg) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("long", [True, False])
async def test_runner_uses_executable_mark_not_intrabar_peak(long):
    broker = PaperBroker(starting_cash=100000, slippage_bps=0, fill_market_on="immediate")
    engine = _mk_engine(broker)
    engine.risk_config = RiskConfig(defer_runner_partials=True)
    broker.update_price("T", 100, NOW)
    order = await broker.submit(OrderRequest(symbol="T", strategy="orb", qty=10,
                                side=OrderSide.BUY if long else OrderSide.SELL,
                                stop_loss=98 if long else 102))
    engine.recent_orders.appendleft(order)
    await engine._drain_fills(NOW)
    # [MODIFIED 2026-12-16]: Test executable-mark vs intrabar-peak invariant at 10R target (P0.1)
    # [PREVIOUS CODE - PRESERVED]:
    # for minute, close in enumerate([109.8, 110.2] if long else [90.2, 89.8], 1):
    #     ts = NOW + timedelta(minutes=minute)
    #     bar = _bar(close, max(close, 110.3 if long else close), min(close, 89.7 if not long else close), close)
    # [NEW CODE]:
    for minute, close in enumerate([119.8, 120.2] if long else [80.2, 79.8], 1):
        ts = NOW + timedelta(minutes=minute)
        bar = _bar(close, max(close, 120.3 if long else close), min(close, 79.7 if not long else close), close)
        broker.update_price("T", close, ts)
        frame = pd.DataFrame([bar], index=[ts])
        await engine._protect_open_winners(await broker.positions(), {"T":frame}, now=ts)
        if minute == 1:
            assert abs((await broker.positions())[0].qty) == 10
    assert not await broker.positions()
    assert len(engine.portfolio.trades) == 1
    # [PREVIOUS CODE - PRESERVED]:
    # assert engine.portfolio.trades[0].r_multiple == pytest.approx(5.1)
    # [NEW CODE]:
    assert engine.portfolio.trades[0].r_multiple == pytest.approx(10.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("hour,attempts", [(10, 1), (8, 0)])
async def test_capped_entry_never_retries_with_wider_stop(monkeypatch, hour, attempts):
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 1, 6, hour)
    monkeypatch.setattr("app.brokers.alpaca.datetime", clock)
    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._client.get_account.return_value.buying_power = "100000"
    broker._client.submit_order.side_effect = Exception(
        '{"base_price":"105.00","message":"stop_loss.stop_price must be >= base_price + 0.01"}')
    result = await broker.submit(OrderRequest(
        symbol="T", side=OrderSide.SELL, qty=100, order_type=OrderType.LIMIT,
        limit_price=100, stop_loss=102, fixed_stop_budget=True), leg="entry")
    assert result.status.value == "rejected"
    assert broker._client.submit_order.call_count == attempts
