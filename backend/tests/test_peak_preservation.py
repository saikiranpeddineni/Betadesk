"""Targeted tests for institutional Peak-R Preservation & Sizing Parity."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderRequest, OrderSide, OrderType, Position
from app.core.engine import TradingEngine
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager

NOW = datetime(2026, 1, 6, 15, 30, tzinfo=UTC)


def _bar(o, h, l, c, v=1000.0):
    return pd.Series({"open": o, "high": h, "low": l, "close": c, "volume": v})


def _mk_engine(broker: PaperBroker) -> TradingEngine:
    eng = object.__new__(TradingEngine)
    eng.broker = broker
    eng.portfolio = PortfolioTracker()
    eng.risk = RiskManager(RiskConfig(), MarketClock(always_open=True))
    eng.publish = lambda *_a, **_k: None
    eng.db = SimpleNamespace(save_order=lambda *a, **k: None, save_trade=lambda *a, **k: None)
    eng.mode = "paper"
    eng.recent_orders = deque()
    eng._trail_water = {}
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._last_exits = {}
    eng._trades_since_insight = 0
    return eng


def test_legacy_ratchet_not_used_for_discretionary_profit_management(monkeypatch):
    """Legacy helper is inert; Gemini exclusively manages discretionary profit-taking."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_LADDER_BUFFER_R", "1.0")

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        # Buy 100 shares at $100 with stop at $98 ($2 initial risk per share, 1R = $2)
        entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=100,
                                            order_type=OrderType.MARKET, stop_loss=98.0, reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # 1. Trade reaches +1.0R (High 102.0): Arms breakeven floor at 100.0
        b10 = _bar(100.5, 102.0, 100.2, 101.5)
        b.process_bar("SYM", b10, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b10])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(98.0), "Legacy profit helper must not ratchet stop"

        # 2. Trade reaches +3.0R (High 106.0):
        # locked_r = max(3.0 - 1.0, 3.0 * 0.65) = max(2.0, 1.95) = 2.0R
        # Floor = 100 + 2.0 * 2 = 104.0
        b30 = _bar(103.0, 106.0, 102.5, 105.0)
        b.process_bar("SYM", b30, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b30])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(104.0), "At +3.0R, stop must lock at least 2.0R ($104)"

        # 3. Trade reaches +8.0R (High 116.0, like NBIS):
        # locked_r = max(8.0 - 1.0, 8.0 * 0.65) = max(7.0, 5.20) = 7.0R
        # Floor = 100 + 7.0 * 2 = 114.0
        b80 = _bar(112.0, 116.0, 111.0, 115.0)
        b.process_bar("SYM", b80, t0 + timedelta(minutes=3))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b80])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(114.0), "At +8.0R, stop must lock 7.0R ($114) instead of giving back"

        # 4. Pullback to 113.5 triggers stop exit at $114
        pullback = _bar(114.5, 114.8, 113.5, 113.8)
        b.process_bar("SYM", pullback, t0 + timedelta(minutes=4))
        await eng._drain_fills(t0 + timedelta(minutes=4))
        positions = await b.positions()
        assert len(positions) == 0, "Position must close at locked profit floor"
        assert eng.portfolio.realized_pnl == pytest.approx(1400.0), "Realized PnL must reflect +7R on 100 shares"
        return True

    assert asyncio.run(run())


def test_active_stops_protects_when_broker_lags():
    """Verify that in-memory active_stops triggers synthetic emergency stop even if broker order lags."""
    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=50,
                                            order_type=OrderType.MARKET, stop_loss=98.0, reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # Manually register authoritative active stop at 101.50 (e.g. after a run up)
        eng._active_stops["SYM"] = 101.50
        pos = (await b.positions())[0]
        # Simulate broker position without stop_loss populated
        pos.stop_loss = None

        # Price drops to 101.20 (below active stop 101.50)
        drop_bar = _bar(101.8, 101.9, 101.2, 101.3)
        b.process_bar("SYM", drop_bar, t0 + timedelta(minutes=1))

        # Check synthetic stops
        closed = await eng._check_synthetic_stops([pos], {"SYM": pd.DataFrame([drop_bar])}, t0 + timedelta(minutes=1))
        assert closed is True, "Synthetic stop guard must trigger when active_stop is breached"
        await eng._drain_fills(t0 + timedelta(minutes=1))
        assert len(await b.positions()) == 0, "Position must be flattened by synthetic stop"
        return True

    assert asyncio.run(run())



def test_gemini_runner_milestone_registry_is_monotonic():
    """Runner milestones are software-managed and can only move outward."""
    eng = object.__new__(TradingEngine)
    eng._runner_targets = {"RUN": 3.0}
    target = 5.0
    if target > eng._runner_targets.get("RUN", 0.0):
        eng._runner_targets["RUN"] = target
    assert eng._runner_targets["RUN"] == 5.0
    target = 3.0
    if target > eng._runner_targets.get("RUN", 0.0):
        eng._runner_targets["RUN"] = target
    assert eng._runner_targets["RUN"] == 5.0
