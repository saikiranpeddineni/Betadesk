import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.core.domain import AccountSnapshot, Order, OrderSide, OrderType, Position, TradeRecord
from app.core.engine import TradingEngine

ET = ZoneInfo("America/New_York")
UTC = timezone.utc


@pytest.mark.parametrize("qty,side", [(10, OrderSide.BUY), (-10, OrderSide.SELL)])
def test_restored_position_uses_matching_latest_fill(qty, side):
    engine = TradingEngine.__new__(TradingEngine)
    opened = datetime(2026, 12, 9, 14, 30, tzinfo=UTC)
    position = Position(symbol="XYZ", qty=qty, avg_entry_price=100, market_price=101)
    entry = Order(
        symbol="XYZ", side=side, qty=10, order_type=OrderType.MARKET,
        filled_qty=10, filled_avg_price=100, filled_at=opened,
    )
    pending = entry.model_copy(update={"filled_at": None, "filled_qty": 0})
    engine.recent_orders = [pending, entry]
    assert engine._matching_position_entry(position) is entry

    exit_fill = entry.model_copy(update={"filled_at": opened + timedelta(minutes=1), "leg": "exit"})
    engine.recent_orders.append(exit_fill)
    assert engine._matching_position_entry(position) is None

    engine.recent_orders = [entry, exit_fill.model_copy(update={"filled_at": opened})]
    assert engine._matching_position_entry(position) is None

    reduction = exit_fill.model_copy(update={
        "id": "partial-exit", "side": OrderSide.SELL if qty > 0 else OrderSide.BUY,
        "filled_qty": 4, "parent_id": entry.id,
    })
    runner = position.model_copy(update={"qty": qty * 0.6})
    engine.recent_orders = [entry, reduction]
    assert engine._matching_position_entry(runner) is entry
    assert engine._matching_position_entry(position) is None
    engine.recent_orders = [entry, reduction.model_copy(update={"parent_id": "different-entry"})]
    assert engine._matching_position_entry(runner) is None

class DummyOrder:
    def __init__(self, symbol, side, qty, px, filled_at, order_type="stop"):
        self.symbol = symbol
        self.side = side
        self.qty = qty
        self.filled_qty = qty
        self.filled_avg_price = px
        self.filled_at = filled_at
        self.type = order_type
        self.order_type = order_type

@pytest.mark.asyncio
async def test_reconcile_offline_trades_detects_and_saves_missing_trade():
    engine = TradingEngine.__new__(TradingEngine)
    engine.mode = "paper"
    engine.recent_orders = []
    engine._session_ticker_losses = {}
    engine.risk = MagicMock()
    engine.risk.symbol_loss_streaks = {}
    
    # Portfolio mock
    engine.portfolio = MagicMock()
    engine.portfolio.trades = []
    engine.portfolio.realized_pnl = 0.0
    engine.portfolio.day_realized_pnl = 0.0
    engine.portfolio.day_trades_today = 0
    
    # Database mock
    engine.db = MagicMock()
    engine.db.get_last_strategy = MagicMock(return_value="orb")
    engine.db.save_trade = MagicMock()
    
    today = date(2026, 10, 23)
    t_entry = datetime(2026, 10, 23, 14, 30, tzinfo=UTC)
    t_exit = datetime(2026, 10, 23, 15, 0, tzinfo=UTC)
    
    # Broker returns 2 closed orders: entry buy and exit sell (stop)
    entry_order = DummyOrder("XYZ", "buy", 100, 50.0, t_entry, "limit")
    entry_order.id = "broker-entry"
    exit_order = DummyOrder("XYZ", "sell", 100, 52.0, t_exit, "stop")
    exit_order.id = "broker-exit"
    
    # [MODIFIED 2026-12-09]: Exercise the actual Alpaca ownership boundary.
    # engine.broker = MagicMock()
    engine.broker = object.__new__(AlpacaBroker)
    engine.broker.get_session_closed_orders = AsyncMock(return_value=[entry_order, exit_order])
    engine.broker.positions = AsyncMock(return_value=[])
    
    # Run reconciliation with an account fill not owned by Betadesk.
    engine.db.get_order_by_id.return_value = None
    await engine._reconcile_offline_trades(today, "paper")
    assert not engine.portfolio.trades
    engine.db.save_trade.assert_not_called()

    # A stored order older than the recent-order cache proves ownership.
    engine.db.get_order_by_id.return_value = MagicMock(
        leg="entry", symbol="XYZ", side=OrderSide.BUY, strategy="orb", stop_loss=49.0,
    )
    await engine._reconcile_offline_trades(today, "paper")
    engine.db.get_order_by_id.assert_called_with(entry_order.id, "paper")
    
    # Verify trade was reconciled
    assert len(engine.portfolio.trades) == 1
    rec = engine.portfolio.trades[0]
    assert rec.symbol == "XYZ"
    assert rec.strategy == "orb" and rec.initial_risk_per_share == 1.0
    assert rec.qty == 100
    assert rec.entry_price == 50.0
    assert rec.exit_price == 52.0
    assert rec.pnl == 200.0
    assert rec.exit_reason == "offline_stop_loss"
    assert engine.portfolio.day_realized_pnl == 200.0
    assert engine.portfolio.day_trades_today == 1
    engine.db.save_trade.assert_called_once()
    
    # Running a second time should not duplicate
    await engine._reconcile_offline_trades(today, "paper")
    assert len(engine.portfolio.trades) == 1
    # [MODIFIED 2026-12-09]: The saved close may use a different price after
    # individual fills were combined; broker identity still prevents a duplicate.
    assert rec.exit_order_id == exit_order.id
    rec.exit_price = 52.01
    await engine._reconcile_offline_trades(today, "paper")
    assert len(engine.portfolio.trades) == 1
    engine.db.save_trade.assert_called_once()

    # A partly recorded order is flagged for review without recreating the close.
    rec.qty = 60
    await engine._reconcile_offline_trades(today, "paper")
    assert len(engine.portfolio.trades) == 1
    engine.db.save_trade.assert_called_once()

    # [MODIFIED 2026-12-09]: Simulate an older, mode-owned opening order.
    # A missing or unbalanced history is insufficient to assign its basis.
    engine.portfolio.trades.clear()
    engine.db.save_trade.reset_mock()
    overnight = DummyOrder("XYZ", "buy", 100, 50.0, t_entry - timedelta(days=3), "limit")
    overnight.id = entry_order.id
    engine.broker.get_session_closed_orders.return_value = [exit_order]
    engine.broker.get_symbol_reconciliation_orders = AsyncMock(return_value=None)
    await engine._reconcile_offline_trades(today, "paper")
    assert not engine.portfolio.trades

    overnight.filled_qty = 90
    engine.broker.get_symbol_reconciliation_orders.return_value = [overnight, exit_order]
    await engine._reconcile_offline_trades(today, "paper")
    assert not engine.portfolio.trades

    overnight.filled_qty = 100
    await engine._reconcile_offline_trades(today, "paper")
    [overnight_close] = engine.portfolio.trades
    assert overnight_close.entry_at == overnight.filled_at
    assert overnight_close.exit_at == t_exit
    assert overnight_close.pnl == 200
    engine.db.save_trade.assert_called_once()
