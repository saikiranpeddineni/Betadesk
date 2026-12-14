"""Sweep B regression tests: broker/orders/scanner/data/risk execution safety."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.brokers.base import StopUpdateStatus, classify_rejection
from app.brokers.paper import PaperBroker
from app.config import RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import (
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Signal,
    SignalAction,
    TradeRecord,
)
from app.data.alpaca_data import AlpacaDataProvider
from app.data.base import bars_stale, normalize_bars
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager, pending_entry_risk
from tests.conftest import MID_SESSION, make_bars

NOW = datetime(2026, 1, 6, 15, 30, tzinfo=UTC)


def make_rm(**cfg_kw) -> RiskManager:
    cfg = RiskConfig(min_price=1.0, min_avg_dollar_volume=1000.0,
                     entry_block_windows="", symbol_cooldown_minutes=0,
                     cooldown_minutes=0, **cfg_kw)
    return RiskManager(cfg, MarketClock(always_open=True))


def ctx(**kw) -> AccountContext:
    base = dict(equity=100_000.0, cash=100_000.0, buying_power=100_000.0,
                positions=[], day_pnl=0.0, session_start_equity=100_000.0,
                peak_equity=100_000.0, day_trades_today=0, is_paper=True)
    base.update(kw)
    return AccountContext(**base)


def bars():
    return enrich(make_bars(120, price=100.0))


def long_sig(**kw) -> Signal:
    b = bars()
    price = float(b["close"].iloc[-1])
    return Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.7,
                  strategy="test", price=price, stop_loss=price - 2.0, **kw)


# ---- 1. rejection classification / decaying cooldown / entry rollback ----

@pytest.mark.parametrize("is_long", [True, False])
def test_directional_entry_waits_for_completed_bar(is_long):
    manager = make_rm()
    frame = bars()
    frame.index = pd.date_range(end=MID_SESSION, periods=len(frame), freq="min")
    price = float(frame.iloc[-1]["close"])
    signal = Signal(symbol="AAPL", strategy="momentum", confidence=0.8, price=price,
                    action=SignalAction.ENTER_LONG if is_long else SignalAction.ENTER_SHORT,
                    stop_loss=price - 2 if is_long else price + 2)
    boundary = frame.iloc[-3]["high" if is_long else "low"]
    frame.loc[frame.index[-2], "close"] = boundary
    frame.loc[frame.index[-1], "close"] = boundary + (1 if is_long else -1)
    decision = manager.evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert decision.approved, decision.reason
    reduced_qty = decision.order.qty
    frame.loc[frame.index[-2], "close"] = boundary + (0.01 if is_long else -0.01)
    decision = make_rm().evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert decision.approved, decision.reason
    assert reduced_qty == int(decision.order.qty * 0.70)


def test_profit_reserve_counts_runner_giveback_and_remembers_peak():
    manager = make_rm(daily_profit_reserve_pct=1)
    runner = Position(symbol="MSFT", qty=-100, avg_entry_price=105,
                      market_price=100, stop_loss=102)
    account = ctx(day_pnl=1150, equity=101150, positions=[runner])
    decision = manager.evaluate_entry(long_sig(), account, bars(), now=MID_SESSION)
    assert not decision.approved and "profit reserve" in decision.reason
    account.positions = []
    account.day_pnl = 900
    account.session_peak_equity = 101150
    decision = manager.evaluate_entry(long_sig(), account, bars(), now=MID_SESSION)
    assert not decision.approved and "profit reserve" in decision.reason
    account.day_pnl = 1050
    decision = manager.evaluate_entry(long_sig(), account, bars(), now=MID_SESSION)
    assert decision.approved and 0 < decision.order.qty <= 25


def test_classify_rejection():
    assert classify_rejection("asset is not shortable") == "non_shortable"
    assert classify_rejection("insufficient buying power") == "insufficient_buying_power"
    assert classify_rejection("40310000 insufficient qty available") == "insufficient_qty"
    assert classify_rejection("whatever") == "other"


def test_rejection_cooldown_decays_and_rolls_back_entry():
    rm = make_rm(rejection_cooldown_minutes=15.0)
    rm.entries_today_by_symbol["SQQQ"] = 1
    kind = rm.record_broker_rejection("SQQQ", "not shortable", now=NOW)
    assert kind == "non_shortable"
    assert "SQQQ" not in rm.entries_today_by_symbol  # rejected != entry
    # blocks shorts, not longs
    assert rm.rejection_block("SQQQ", is_short=True, now=NOW)
    assert rm.rejection_block("SQQQ", is_short=False, now=NOW) is None
    # expires
    assert rm.rejection_block("SQQQ", True, now=NOW + timedelta(minutes=16)) is None
    # repeat rejection doubles the cooldown
    rm.record_broker_rejection("SQQQ", "not shortable", now=NOW)
    rm.record_broker_rejection("SQQQ", "not shortable", now=NOW)
    assert rm.rejection_block("SQQQ", True, now=NOW + timedelta(minutes=20))
    # BP rejection blocks both sides
    rm.record_broker_rejection("AAPL", "insufficient buying power", now=NOW)
    assert rm.rejection_block("AAPL", is_short=False, now=NOW)


def test_shortability_metadata_guard():
    rm = make_rm()
    sig = Signal(symbol="XYZ", action=SignalAction.ENTER_SHORT, confidence=0.7,
                 strategy="test", shortable=False)
    assert not rm.is_entry_permitted(sig, now=NOW).approved
    sig2 = Signal(symbol="XYZ", action=SignalAction.ENTER_SHORT, confidence=0.7,
                  strategy="test", easy_to_borrow=False)
    assert not rm.is_entry_permitted(sig2, now=NOW).approved
    sig3 = Signal(symbol="XYZ", action=SignalAction.ENTER_LONG, confidence=0.7,
                  strategy="test", shortable=False)
    assert rm.is_entry_permitted(sig3, now=NOW).approved  # longs unaffected


# ---- 4. spread gate / stale bars ----

def test_spread_gate_derisks_wide_quote():
    rm = make_rm(max_spread_pct=0.5, max_spread_atr_mult=0.0)
    b = bars()
    price = float(b["close"].iloc[-1])
    sig = long_sig(bid=price - 1.0, ask=price + 1.0)  # ~2% spread
    dec = rm.evaluate_entry(sig, ctx(), b, now=MID_SESSION)
    assert dec.approved and dec.order.qty >= 1  # wide spread derisks
    sig_ok = long_sig(bid=price - 0.01, ask=price + 0.01)
    ok = rm.evaluate_entry(sig_ok, ctx(), b, now=MID_SESSION)
    assert ok.approved and ok.order.qty > dec.order.qty


def test_stale_bar_rejected():
    rm = make_rm(max_bar_age_minutes=10.0)
    b = bars()  # last bar ~16:29 UTC
    dec = rm.evaluate_entry(long_sig(), ctx(), b,
                            now=datetime(2026, 1, 6, 18, 0, tzinfo=UTC))
    assert not dec.approved and "stale" in dec.reason


def test_quote_spread_properties():
    q = Quote(symbol="A", price=100.0, bid=99.9, ask=100.1)
    assert q.spread == pytest.approx(0.2)
    assert q.spread_pct == pytest.approx(0.2)
    assert Quote(symbol="A", price=100.0).spread is None


# ---- 6. pending-entry heat + BP reservation ----

def test_pending_entry_risk_counted():
    pending = [Order(symbol="MSFT", side=OrderSide.BUY, qty=100,
                     order_type=OrderType.LIMIT, limit_price=100.0,
                     stop_loss=98.0, status=OrderStatus.SUBMITTED)]
    total, long_risk, short_risk = pending_entry_risk(pending, [])
    assert total == pytest.approx(200.0) and long_risk == pytest.approx(200.0)
    rm = make_rm(max_portfolio_heat_pct=0.25)  # $250 cap on $100k
    dec = rm.evaluate_entry(long_sig(), ctx(pending_orders=pending), bars(),
                            now=MID_SESSION)
    # Soft heat cap: pending heat scales the entry down, never blocks it.
    assert dec.approved, dec.reason
    baseline = make_rm().evaluate_entry(long_sig(), ctx(), bars(), now=MID_SESSION)
    assert dec.order.qty < baseline.order.qty


def test_pending_notional_reserves_buying_power():
    pending = [Order(symbol="MSFT", side=OrderSide.BUY, qty=999,
                     order_type=OrderType.LIMIT, limit_price=100.0,
                     stop_loss=98.0, status=OrderStatus.SUBMITTED)]
    rm = make_rm()
    dec = rm.evaluate_entry(long_sig(), ctx(pending_orders=pending), bars(),
                            now=MID_SESSION)
    assert not dec.approved  # BP almost fully reserved by pending entry


def test_zero_buying_power_fails_closed_for_shorts():
    rm = make_rm()
    b = bars()
    price = float(b["close"].iloc[-1])
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_SHORT, confidence=0.7,
                 strategy="test", price=price, stop_loss=price + 2.0)
    dec = rm.evaluate_entry(sig, ctx(cash=0.0, buying_power=0.0), b, now=MID_SESSION)
    assert not dec.approved and "buying power" in dec.reason


def test_pending_unknown_derisks_last_known():
    rm = make_rm()
    dec = rm.evaluate_entry(long_sig(), ctx(pending_unknown=True), bars(),
                            now=MID_SESSION)
    assert dec.approved and dec.order.qty >= 1  # unknown pending derisks, never blocks all


# ---- 8. true symbol daily P&L ----

def _trade(pnl: float, symbol: str = "MU") -> TradeRecord:
    return TradeRecord(symbol=symbol, side="long", qty=10, entry_price=100.0,
                       exit_price=100.0 + pnl / 10, entry_at=NOW,
                       exit_at=NOW + timedelta(minutes=30), pnl=pnl,
                       pnl_pct=pnl / 100.0, r_multiple=pnl / 100.0,
                       strategy="test")


def test_symbol_daily_pnl_not_streak():
    rm = make_rm(symbol_max_daily_losses=2, symbol_max_daily_loss_dollars=600.0)
    rm.on_trade_closed(_trade(500.0), now=NOW)
    rm.on_trade_closed(_trade(-100.0), now=NOW)
    rm.on_trade_closed(_trade(-100.0), now=NOW)
    assert rm.symbol_daily_pnl["MU"] == pytest.approx(300.0)
    # Net-positive symbol must NOT be locked despite 2 losses.
    b = bars()
    price = float(b["close"].iloc[-1])
    sig = Signal(symbol="MU", action=SignalAction.ENTER_LONG, confidence=0.7,
                 strategy="test", price=price, stop_loss=price - 2.0)
    dec = rm.evaluate_entry(sig, ctx(), b, now=MID_SESSION)
    assert "daily" not in dec.reason or dec.approved


def test_symbol_daily_pnl_derisk_after_win_between_losses():
    rm = make_rm(symbol_max_daily_losses=2, symbol_max_daily_loss_dollars=600.0)
    rm.on_trade_closed(_trade(-400.0), now=NOW)
    rm.on_trade_closed(_trade(50.0), now=NOW)   # win must not erase damage
    rm.on_trade_closed(_trade(-400.0), now=NOW)
    assert rm.symbol_daily_pnl["MU"] == pytest.approx(-750.0)
    b = bars()
    price = float(b["close"].iloc[-1])
    sig = Signal(symbol="MU", action=SignalAction.ENTER_LONG, confidence=0.7,
                 strategy="test", price=price, stop_loss=price - 2.0)
    dec = rm.evaluate_entry(sig, ctx(), b, now=MID_SESSION)
    assert dec.approved, dec.reason  # no-halt: derisked, not locked out
    assert rm.risk_appetite(ctx(), sig, MID_SESSION) < 1.0


# ---- 3. stop geometry: R:R + sub-$1 rounding ----

def test_reward_risk_rechecked_after_widening_derisks():
    rm = make_rm(min_reward_risk=1.0, min_stop_pct=0.45, reject_sub_floor_stops=False)
    b = bars()
    price = float(b["close"].iloc[-1])
    # Tight TP (0.3) vs widened stop (~0.45% of ~100 = 0.45+): R:R < 1.
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.7,
                 strategy="test", price=price, stop_loss=price - 0.1,
                 take_profit=price + 0.3)
    dec = rm.evaluate_entry(sig, ctx(), b, now=MID_SESSION)
    assert dec.approved and dec.order.qty >= 1  # widened-stop R:R derisks to floor


# ---- 5. data validity / feed ----

def test_normalize_bars_drops_invalid_ohlc():
    idx = pd.date_range("2026-01-06 14:30", periods=4, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "open": [100.0, 100.0, 0.0, 100.0],
        "high": [101.0, 99.0, 101.0, float("nan")],   # high<low, nan
        "low": [99.0, 100.5, 99.0, 99.0],
        "close": [100.5, 100.2, 100.0, 100.0],
        "volume": [1000.0, 1000.0, 1000.0, 1000.0],
    }, index=idx)
    out = normalize_bars(df)
    assert len(out) == 1


def test_bars_stale_helper():
    df = make_bars(10)
    assert bars_stale(df, df.index[-1].to_pydatetime() + timedelta(minutes=30), 10)
    assert not bars_stale(df, df.index[-1].to_pydatetime() + timedelta(minutes=5), 10)


def test_alpaca_feed_config_and_downgrade():
    with pytest.raises(ValueError):
        AlpacaDataProvider("k", "s", feed="bogus")
    prov = object.__new__(AlpacaDataProvider)
    prov.feed = "sip"
    prov._feed_downgraded = False
    assert prov._maybe_downgrade_feed(Exception("403 subscription required for SIP"))
    assert prov.feed == "iex"
    assert Settings(alpaca_data_feed="sip").alpaca_data_feed == "sip"
    with pytest.raises(ValueError):
        Settings(alpaca_data_feed="nope")


# ---- broker typed stop results ----

async def test_paper_stop_typed_and_subdollar_precision():
    b = PaperBroker(starting_cash=100_000, slippage_bps=0.0)
    b.update_price("PENNY", 0.50, NOW)
    order = await b.submit(OrderRequest(symbol="PENNY", side=OrderSide.BUY, qty=100,
                                        stop_loss=0.475))
    assert order.status == OrderStatus.FILLED
    res = await b.update_stop_loss("PENNY", 0.4899)
    assert res.ok and res.status == StopUpdateStatus.UPDATED
    pos = (await b.positions())[0]
    assert pos.stop_loss == pytest.approx(0.4899)  # not cent-rounded to 0.49
    res2 = await b.update_stop_loss("PENNY", 0.48)  # downgrade
    assert res2.status == StopUpdateStatus.ALREADY_BETTER and res2.hedged
    res3 = await b.update_stop_loss("NOPE", 1.0)
    assert res3.status == StopUpdateStatus.NO_POSITION


async def test_paper_submit_rejects_invalid_limit():
    b = PaperBroker(starting_cash=100_000, slippage_bps=0.0)
    b.update_price("AAPL", 100.0, NOW)
    order = await b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10,
                                        order_type=OrderType.LIMIT, limit_price=None))
    assert order.status == OrderStatus.REJECTED


def _alpaca_broker() -> AlpacaBroker:
    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._meta = {}
    broker._working_entry_ids = set()
    broker._fills = []
    broker._emitted_qty = {}
    broker._symbol_meta = {}
    broker._trail_meta = {}
    return broker


async def test_alpaca_stop_restore_after_failed_replacement():
    """Cancel-all-then-fail must restore the original stop, not go naked."""
    broker = _alpaca_broker()
    stop_leg = SimpleNamespace(id="stop-1", type="stop", side="sell", qty="10",
                               stop_price="98.00", limit_price=None)
    broker._client.get_orders = MagicMock(return_value=[stop_leg])
    broker._client.get_open_position = MagicMock(
        return_value=SimpleNamespace(qty="10", current_price="100.00"))
    broker._client.replace_order_by_id = MagicMock(
        side_effect=Exception('{"code":42210000,"message":"advanced orders"}'))
    broker._client.cancel_order_by_id = MagicMock()
    # New stop placement fails, restore succeeds.
    broker._client.submit_order = MagicMock(side_effect=[
        Exception("boom"), Exception("boom"), Exception("boom"),
        SimpleNamespace(id="restored-1"),
    ])
    res = await broker.update_stop_loss("AAPL", 99.0)
    assert not res.ok
    assert res.hedged is True  # original stop restored
    assert broker._client.submit_order.call_count == 4


async def test_alpaca_stop_qty_clamped_to_held():
    broker = _alpaca_broker()
    stop_leg = SimpleNamespace(id="stop-1", type="stop", side="sell", qty="100",
                               stop_price="98.00", limit_price=None)
    broker._client.get_orders = MagicMock(return_value=[stop_leg])
    broker._client.get_open_position = MagicMock(
        return_value=SimpleNamespace(qty="40", current_price="100.00"))
    broker._client.replace_order_by_id = MagicMock(
        return_value=SimpleNamespace(id="new-1"))
    res = await broker.update_stop_loss("AAPL", 99.0)
    assert res.ok
    req = broker._client.replace_order_by_id.call_args[0][1]
    assert req.qty == 40  # held qty, not stale leg qty 100


async def test_alpaca_resize_clamps_and_reports_failure():
    broker = _alpaca_broker()
    stop_leg = SimpleNamespace(id="stop-1", type="stop", side="sell", qty="100",
                               stop_price="98.00", limit_price=None)
    broker._client.get_orders = MagicMock(return_value=[stop_leg])
    broker._client.get_open_position = MagicMock(
        return_value=SimpleNamespace(qty="40", current_price="100.00"))
    broker._client.replace_order_by_id = MagicMock(return_value=SimpleNamespace(id="x"))
    assert await broker.resize_protective_orders("AAPL", 80) is True
    req = broker._client.replace_order_by_id.call_args[0][1]
    assert req.qty == 40
    # No protective legs -> explicit False, not silent success.
    broker._client.get_orders = MagicMock(return_value=[])
    assert await broker.resize_protective_orders("AAPL", 10) is False


async def test_alpaca_flatten_no_fake_orders_on_failure():
    broker = _alpaca_broker()
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100, market_price=100)
    broker.positions = AsyncMock(return_value=[pos])
    broker._client.close_all_positions = MagicMock(side_effect=Exception("down"))
    broker.close_position = AsyncMock(return_value=None)
    orders = await broker.flatten_all(reason="halt")
    assert orders == []  # no placeholder 'submitted' orders for a failed flatten


async def test_alpaca_submit_buying_power_precheck():
    broker = _alpaca_broker()
    broker._client.get_account = MagicMock(
        return_value=SimpleNamespace(buying_power="1000"))
    broker._client.submit_order = MagicMock()
    order = await broker.submit(OrderRequest(
        symbol="AAPL", side=OrderSide.BUY, qty=100, order_type=OrderType.LIMIT,
        limit_price=100.0, stop_loss=98.0))
    assert order.status == OrderStatus.REJECTED
    assert "buying power" in order.reason
    broker._client.submit_order.assert_not_called()


async def test_alpaca_submit_geometry_precheck():
    broker = _alpaca_broker()
    order = await broker.submit(OrderRequest(
        symbol="AAPL", side=OrderSide.BUY, qty=10, order_type=OrderType.LIMIT,
        limit_price=100.0, stop_loss=101.0))
    assert order.status == OrderStatus.REJECTED


# ---- 7. engine flatten retry ----

async def test_engine_flatten_with_retry_until_flat():
    from app.core.engine import TradingEngine
    eng = object.__new__(TradingEngine)
    eng.broker = MagicMock()
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100, market_price=100)
    eng.broker.positions = AsyncMock(side_effect=[[pos], [pos], [pos], []])
    eng.broker.flatten_all = AsyncMock(return_value=[])
    eng.insights = MagicMock()
    eng.publish = MagicMock()
    assert await eng._flatten_with_retry("halt", max_attempts=3) is True
    assert eng.broker.flatten_all.call_count == 2


async def test_engine_flatten_escalates_when_never_flat():
    from app.core.engine import TradingEngine
    eng = object.__new__(TradingEngine)
    eng.broker = MagicMock()
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100, market_price=100)
    eng.broker.positions = AsyncMock(return_value=[pos])
    eng.broker.flatten_all = AsyncMock(return_value=[])
    eng.insights = MagicMock()
    eng.insights.on_risk_event.return_value.model_dump.return_value = {}
    eng.publish = MagicMock()
    assert await eng._flatten_with_retry("halt", max_attempts=2) is False
    eng.publish.assert_called()  # escalation insight


@pytest.mark.parametrize("strategy,flag", [
    ("momentum", "confirm_momentum_break"),
    ("gap_and_go", "confirm_gap_long_break"),
    ("vwap_reversion", "vwap_long_reclaim"),
    ("vwap_reversion", "vwap_short_break"),
])
def test_optional_range_confirmation(strategy, flag):
    frame = bars()
    frame.index = pd.date_range(end=MID_SESSION, periods=len(frame), freq="min")
    price = float(frame.iloc[-1]["close"])
    long = flag != "vwap_short_break"
    direction = 1 if long else -1
    signal = Signal(symbol="AAPL", strategy=strategy, confidence=0.8, price=price,
                    action=SignalAction.ENTER_LONG if long else SignalAction.ENTER_SHORT,
                    stop_loss=price - 2 * direction, take_profit=price + 4 * direction)
    boundary = frame.iloc[-3]["high" if long else "low"]
    frame.loc[frame.index[-2], "close"] = boundary
    frame.loc[frame.index[-1], "close"] = boundary + direction
    decision = make_rm(**{flag: True}).evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert not decision.approved and "no confirmed break" in decision.reason
    if strategy == "vwap_reversion":
        opposite = make_rm(vwap_long_reclaim=not long, vwap_short_break=long)
        decision = opposite.evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
        assert decision.approved, decision.reason
    frame.loc[frame.index[-2], "close"] = boundary + direction * 0.01
    decision = make_rm(**{flag: True}).evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert decision.approved, decision.reason


@pytest.mark.parametrize("reward,approved", [(2, False), (4, True)])
def test_rsi2_net_reward_floor(reward, approved):
    frame = bars()
    price = float(frame.iloc[-1]["close"])
    signal = Signal(symbol="AAPL", strategy="rsi2_reversion", confidence=0.8, price=price,
                    action=SignalAction.ENTER_LONG, stop_loss=price - 2, take_profit=price + reward)
    manager = make_rm(rsi2_min_net_reward_risk=1)
    decision = manager.evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert decision.approved == approved, decision.reason
    if not approved:
        assert "insufficient net reward" in decision.reason
