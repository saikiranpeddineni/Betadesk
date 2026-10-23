import asyncio
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo
import pytest

from app.core.domain import AccountSnapshot, Order, OrderSide, Position, TradeRecord
from app.core.engine import TradingEngine

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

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
    exit_order = DummyOrder("XYZ", "sell", 100, 52.0, t_exit, "stop")
    
    engine.broker = MagicMock()
    engine.broker.get_session_closed_orders = AsyncMock(return_value=[entry_order, exit_order])
    engine.broker.positions = AsyncMock(return_value=[])
    
    # Run reconciliation
    await engine._reconcile_offline_trades(today, "paper")
    
    # Verify trade was reconciled
    assert len(engine.portfolio.trades) == 1
    rec = engine.portfolio.trades[0]
    assert rec.symbol == "XYZ"
    assert rec.qty == 100
    assert rec.entry_price == 50.0
    assert rec.exit_price == 52.0
    assert rec.pnl == 200.0
    assert rec.exit_reason == "stop_loss"
    assert engine.portfolio.day_realized_pnl == 200.0
    assert engine.portfolio.day_trades_today == 1
    engine.db.save_trade.assert_called_once()
    
    # Running a second time should not duplicate
    await engine._reconcile_offline_trades(today, "paper")
    assert len(engine.portfolio.trades) == 1
