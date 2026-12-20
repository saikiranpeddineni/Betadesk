"""Tests for already-booked duplicate fill suppression vs genuine foreign fills."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from app.brokers.base import Fill
from app.config import RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import OrderSide, TradeRecord
from app.core.engine import TradingEngine
from app.db.database import Database
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import RiskManager


def _make_engine(tmp_path) -> tuple[TradingEngine, Database, MagicMock]:
    db = Database(tmp_path / "test_q_booked.db")
    settings = Settings(mode="paper", enable_live_trading=False)
    eng = TradingEngine(settings, db)
    broker = MagicMock()
    broker.drain_fills = MagicMock(return_value=[])
    eng.broker = broker
    eng.risk_config = RiskConfig()
    eng.portfolio = PortfolioTracker()
    eng.risk = RiskManager(eng.risk_config, MarketClock())
    eng._reconcile_requested = False
    return eng, db, broker


def _save_closed_trade(
    db: Database,
    *,
    symbol: str,
    qty: float,
    exit_order_id: str,
    ts: datetime,
    mode: str = "paper",
) -> None:
    tr = TradeRecord(
        symbol=symbol,
        side="long",
        qty=qty,
        entry_price=30.0,
        exit_price=29.5,
        pnl=-0.5 * qty,
        pnl_pct=-1.67,
        entry_at=ts - timedelta(minutes=5),
        exit_at=ts,
        strategy="vwap_reversion",
        exit_reason="stop_loss",
        exit_order_id=exit_order_id,
    )
    db.save_trade(tr, mode)


def test_db_get_booked_trade_qty_sums_partial_exits(tmp_path):
    db = Database(tmp_path / "test_qty.db")
    t0 = datetime(2026, 12, 15, 15, 15, tzinfo=UTC)
    _save_closed_trade(db, symbol="AAOI", qty=200.0, exit_order_id="ord-sum-1", ts=t0)
    _save_closed_trade(db, symbol="AAOI", qty=233.0, exit_order_id="ord-sum-1", ts=t0 + timedelta(seconds=1))
    _save_closed_trade(db, symbol="NET", qty=60.0, exit_order_id="ord-other", ts=t0)
    assert db.get_booked_trade_qty_for_order("ord-sum-1", "paper") == pytest.approx(433.0)
    assert db.get_booked_trade_qty_for_order("ord-missing", "paper") == 0.0
    assert db.get_booked_trade_qty_for_order("ord-sum-1", "live") == 0.0


@pytest.mark.asyncio
async def test_already_booked_duplicate_fill_skips_quarantine_and_reconcile(tmp_path):
    eng, db, broker = _make_engine(tmp_path)
    t0 = datetime(2026, 12, 15, 15, 15, tzinfo=UTC)
    _save_closed_trade(db, symbol="AAOI", qty=433.0, exit_order_id="4e9d949b-dup", ts=t0)

    dup_fill = Fill(
        order_id="4e9d949b-dup",
        symbol="AAOI",
        side=OrderSide.SELL,
        qty=433.0,
        order_filled_qty=433.0,
        price=30.35,
        ts=t0,
        strategy="vwap_reversion",
        reason="late replay",
    )
    broker.drain_fills.return_value = [dup_fill]
    await eng._drain_fills(t0)

    assert getattr(eng, "_quarantined_fills", []) == []
    assert db.get_setting("quarantined_fills", default=[], mode="paper") == []
    assert eng._reconcile_requested is False
    assert eng.portfolio.trades == []


@pytest.mark.asyncio
async def test_partial_unbooked_residual_still_quarantines_and_requests_reconcile(tmp_path):
    eng, db, broker = _make_engine(tmp_path)
    t0 = datetime(2026, 12, 15, 16, 26, tzinfo=UTC)
    _save_closed_trade(db, symbol="NET", qty=40.0, exit_order_id="d1e4ad85-part", ts=t0)

    # Broker cumulative filled qty is 60 while DB only recorded 40 -> must quarantine!
    residual = Fill(
        order_id="d1e4ad85-part",
        symbol="NET",
        side=OrderSide.BUY,
        qty=20.0,
        order_filled_qty=60.0,
        price=339.50,
        ts=t0,
        strategy="vwap_reversion",
        reason="residual fill",
    )
    broker.drain_fills.return_value = [residual]
    await eng._drain_fills(t0)

    q = db.get_setting("quarantined_fills", default=[], mode="paper")
    assert len(q) == 1 and q[0]["order_id"] == "d1e4ad85-part"
    assert eng._reconcile_requested is True


@pytest.mark.asyncio
async def test_genuine_unbooked_foreign_fill_still_quarantines(tmp_path):
    eng, db, broker = _make_engine(tmp_path)
    t0 = datetime(2026, 12, 16, 18, 46, tzinfo=UTC)
    foreign = Fill(
        order_id="fc66bf5c-foreign",
        symbol="AVGO",
        side=OrderSide.BUY,
        qty=1.0,
        price=359.80,
        ts=t0,
        strategy="alpaca",
        reason="external execution",
    )
    broker.drain_fills.return_value = [foreign]
    await eng._drain_fills(t0)

    q = db.get_setting("quarantined_fills", default=[], mode="paper")
    assert len(q) == 1 and q[0]["symbol"] == "AVGO"
    assert eng._reconcile_requested is True


@pytest.mark.asyncio
async def test_zero_qty_notification_still_ignored_without_quarantine(tmp_path):
    eng, db, broker = _make_engine(tmp_path)
    t0 = datetime(2026, 12, 16, 19, 12, tzinfo=UTC)
    notice = Fill(
        order_id="b9062836-cancel",
        symbol="SNOW",
        side=OrderSide.BUY,
        qty=0.0,
        price=0.0,
        ts=t0,
        strategy="alpaca",
        reason="canceled",
    )
    broker.drain_fills.return_value = [notice]
    await eng._drain_fills(t0)

    assert db.get_setting("quarantined_fills", default=[], mode="paper") == []
    assert eng._reconcile_requested is False
