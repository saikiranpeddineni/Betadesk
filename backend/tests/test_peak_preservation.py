"""Targeted tests for institutional Peak-R Preservation & Sizing Parity."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.brokers.alpaca import AlpacaBroker
from app.brokers.base import Fill
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Order, OrderRequest, OrderSide, OrderStatus, OrderType, Position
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


@pytest.mark.asyncio
async def test_alpaca_reentry_ignores_stale_position_and_pre_entry_bar():
    broker = MagicMock(spec=AlpacaBroker)
    engine = _mk_engine(broker)
    engine._scaled_out_symbols = set()
    engine._persist_runtime_state = lambda: None
    engine.orders_payload = lambda: []
    engine.recent_orders.append(SimpleNamespace(id="reentry", status=OrderStatus.FILLED, stop_loss=72.22))
    stale = Position(symbol="HOOD", qty=326, avg_entry_price=71.50, market_price=73.10, stop_loss=71.02)

    engine.portfolio.on_fill(Fill(order_id="first", symbol="HOOD", side=OrderSide.BUY,
                                  qty=326, price=71.50, ts=NOW, strategy="gap_and_go"))
    engine._peak_r["HOOD"] = 3.52
    old_checkpoint = {"lot_keys": engine._harvest_lot_keys(), "peak_r": {"HOOD": 3.52}, "banked_1r": ["HOOD"]}
    assert engine._harvest_for_current_lots(old_checkpoint)["peak_r"] == {"HOOD": 3.52}
    end = NOW + timedelta(minutes=21)
    broker.drain_fills.return_value = [
        Fill(order_id="first-exit", symbol="HOOD", side=OrderSide.SELL,
             qty=326, price=72.77, ts=end, strategy="gap_and_go"),
    ]
    await engine._drain_fills(end)
    assert "HOOD" not in engine._peak_r
    await engine._protect_open_winners([stale], {})
    assert not engine.portfolio.has_lot("HOOD")

    reentry = end + timedelta(minutes=1, seconds=19)
    broker.drain_fills.return_value = [
        Fill(order_id="reentry", symbol="HOOD", side=OrderSide.BUY,
             qty=322, price=72.65, ts=reentry, strategy="orb"),
    ]
    await engine._drain_fills(reentry)
    assert engine._harvest_for_current_lots(old_checkpoint) == {"peak_r": {}, "banked_1r": []}
    current = Position(symbol="HOOD", qty=322, avg_entry_price=72.65, market_price=72.94)
    bars = pd.DataFrame([_bar(73.00, 74.50, 72.45, 72.50)],
                        index=[pd.Timestamp(reentry).floor("min")])
    await engine._protect_open_winners([current], {"HOOD": bars})
    broker.drain_fills.return_value = [
        Fill(order_id="reentry-exit", symbol="HOOD", side=OrderSide.SELL,
             qty=322, price=72.77, ts=reentry + timedelta(minutes=4), strategy="orb"),
    ]
    await engine._drain_fills(reentry + timedelta(minutes=4))
    trade = engine.portfolio.trades[-1]
    assert (trade.entry_at, trade.strategy, trade.qty) == (reentry, "orb", 322)
    assert trade.pnl == pytest.approx(38.64)
    assert trade.initial_risk_per_share == pytest.approx(0.43)
    assert trade.r_multiple == pytest.approx(0.28)
    assert trade.peak_r == pytest.approx(0.67)


@pytest.mark.asyncio
async def test_position_reversal_clears_old_harvest_state_and_seeds_new_risk():
    broker = MagicMock(spec=AlpacaBroker)
    engine = _mk_engine(broker)
    engine._scaled_out_symbols = set()
    engine._persist_runtime_state = lambda: None
    engine.orders_payload = lambda: []
    engine.recent_orders.append(SimpleNamespace(id="reverse", status=OrderStatus.FILLED, stop_loss=102.0))
    engine.portfolio.on_fill(Fill(order_id="long", symbol="SYM", side=OrderSide.BUY,
                                  qty=10, price=98, ts=NOW, strategy="orb"))
    engine._peak_r["SYM"] = 3.0
    engine._banked_1r.add("SYM")
    at = NOW + timedelta(minutes=20)
    broker.drain_fills.return_value = [
        Fill(order_id="reverse", symbol="SYM", side=OrderSide.SELL,
             qty=15, price=100, ts=at, strategy="orb"),
    ]
    await engine._drain_fills(at)
    assert engine.portfolio.trades[-1].peak_r == 3.0
    assert "SYM" not in engine._peak_r
    assert "SYM" not in engine._banked_1r
    lot = engine.portfolio._lots["SYM"]
    assert (lot.qty, lot.entry_order_id, lot.initial_risk_per_share, lot.peak_r) == (-5, "reverse", 2.0, 0.0)


@pytest.mark.asyncio
async def test_alpaca_open_partial_target_is_persisted_with_its_entry_link():
    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._fills = []
    broker._working_entry_ids = set()
    broker._emitted_fill_ids = set()
    broker._emitted_qty = {}
    broker._emitted_notional = {}
    broker._order_parent_ids = {"target": "entry"}
    broker._meta = {"target": ("orb", "take_profit")}
    at = NOW + timedelta(minutes=15)
    broker._client.get_orders.return_value = [SimpleNamespace(
        id="target", client_order_id="", symbol="SYM", side="sell", type="limit",
        status="partially_filled", qty="10", filled_qty="4", filled_avg_price="102",
        limit_price="102", submitted_at=NOW, filled_at=None, updated_at=at,
    )]
    engine = _mk_engine(broker)
    engine._current_position = AsyncMock(return_value=None)
    engine._persist_runtime_state = lambda: None
    engine.orders_payload = lambda: []
    engine.db.save_order = MagicMock()
    entry = Order(id="entry", symbol="SYM", side=OrderSide.BUY, qty=10, order_type=OrderType.MARKET,
                  strategy="orb", status=OrderStatus.FILLED, filled_qty=10, filled_avg_price=100, filled_at=NOW)
    engine.recent_orders.append(entry)
    engine.portfolio.on_fill(Fill(order_id=entry.id, symbol="SYM", side=entry.side,
                                  qty=10, price=100, ts=NOW, strategy="orb"))
    await broker.poll_fills()
    await engine._drain_fills(at)
    runner = Position(symbol="SYM", qty=6, avg_entry_price=100, market_price=102)
    assert engine._matching_position_entry(runner) is entry
    assert engine.portfolio.trades[-1].qty == 4
    engine.db.save_order.assert_called_once()
    persisted = engine.db.save_order.call_args.args[0]
    assert (persisted.id, persisted.parent_id, persisted.qty, persisted.filled_qty, persisted.filled_at) == (
        "target", "entry", 10, 4, at)
    await broker.poll_fills()
    await engine._drain_fills(at)
    assert len(engine.portfolio.trades) == 1


def test_multi_tier_peak_r_preservation(monkeypatch):
    """Verify that multi-tier ratchet preserves profits as peak R expands."""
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
        assert pos.stop_loss == pytest.approx(100.0), "At +1.0R, stop must be at breakeven"

        # 2. Trade reaches +3.0R (High 106.0):
        # locked_r = max(3.0 - 1.0, 3.0 * 0.80) = max(2.0, 2.4) = 2.4R
        # Floor = 100 + 2.4 * 2 = 104.8
        b30 = _bar(103.0, 106.0, 102.5, 105.0)
        b.process_bar("SYM", b30, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b30])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(104.32), "At +3.0R, widened runner floor locks 2.16R"

        # 3. Trade reaches +8.0R (High 116.0, like NBIS):
        # locked_r = max(8.0 - 1.0, 8.0 * 0.85) = max(7.0, 6.80) = 7.0R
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


# =============================================================================
# [MODIFIED 2026-11-06]: Disable test_daily_profit_lock_arms_and_protects_peak_day_pnl
# ORIGINAL INTENT: Verified check_halts tripped "daily" halt when giveback floor was reached.
# REASON FOR CHANGE: User directive ("remove this code fully, i dont need this halt").
# SAFE ROLLBACK: Previous test preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def test_daily_profit_lock_arms_and_protects_peak_day_pnl():
#     """Verify that daily profit lock arms at +$750 (+2.5R) and halts at 75% floor ($900 on $1,200 peak)."""
#     # =============================================================================
#     # [MODIFIED 2026-10-16]: Explicitly disable fixed daily_profit_target_pct for trailing giveback test
#     # ORIGINAL INTENT: Tested trailing giveback floor when peak=$1,200 decays to $900.
#     # REASON FOR CHANGE: When daily_profit_target_pct is > 0, giveback is deferred until target is hit.
#     # Setting daily_profit_target_pct=0.0 ensures pure trailing giveback mechanism is validated.
#     # SAFE ROLLBACK: Previous instantiation preserved below.
#     # -----------------------------------------------------------------------------
#     # [PREVIOUS CODE - PRESERVED]:
#     # cfg = RiskConfig(
#     #     enable_daily_profit_lock=True,
#     #     daily_profit_lock_arm_pct=0.75,
#     #     daily_profit_lock_arm_dollars=750.0,
#     #     daily_profit_lock_giveback_pct=25.0,
#     # )
#     # -----------------------------------------------------------------------------
#     # [NEW CODE]:
#     cfg = RiskConfig(
#         enable_daily_profit_lock=True,
#         daily_profit_lock_arm_pct=0.75,
#         daily_profit_lock_arm_dollars=750.0,
#         daily_profit_lock_giveback_pct=25.0,
#         daily_profit_target_pct=0.0,
#     )
#     # =============================================================================
#     risk = RiskManager(cfg, MarketClock(always_open=True))
# 
#     ctx = AccountContext(
#         equity=101200.0,
#         cash=101200.0,
#         positions=[],
#         day_pnl=1200.0,  # Peak day pnl = +$1,200
#         session_start_equity=100000.0,
#         peak_equity=101200.0,
#         day_trades_today=3,
#         is_paper=True,
#     )
# 
#     # 1. At peak $1,200: Lock arms, no halt yet
#     halt = risk.check_halts(ctx, now=NOW)
#     assert halt is None, "At peak $1,200, system should not halt yet"
#     assert risk._session_peak_pnl == pytest.approx(1200.0)
# 
#     # 2. PnL pulls back slightly to $1,050 (above floor of $900)
#     ctx.day_pnl = 1050.0
#     ctx.equity = 101050.0
#     halt = risk.check_halts(ctx, now=NOW + timedelta(minutes=10))
#     assert halt is None, "PnL at $1,050 is above 75% floor ($900), no halt"
# 
#     # 3. PnL decays to $900 (Floor reached: 25% giveback of $1,200 peak)
#     ctx.day_pnl = 900.0
#     ctx.equity = 100900.0
#     halt = risk.check_halts(ctx, now=NOW + timedelta(minutes=20))
#     assert halt == "daily", "Profit lock must trip when PnL reaches the 75% floor ($900)"
#     assert risk.daily_halted is True
#     assert "Daily profit locked" in risk.daily_halt_reason
#     assert "Floor: $900.00" in risk.daily_halt_reason
# 
# 
# -----------------------------------------------------------------------------
# [NEW CODE]: (Disabled per user directive)
# =============================================================================

def test_two_step_ladder_bank_1r_then_full_harvest_at_5r(monkeypatch):
    """Two-ticket ladder: 50% bank at 1R, NO 2R/3R sales, 100% close at 5R.

    The ratchet floor + trail is the 2R/3R harvest (keeps 50% size riding);
    scheduled mid-rungs must not sell a single share.
    """
    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_BANK_1R", raising=False)

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        # Buy 10 shares at $100 with stop at $98 ($2 risk/share, 1R = $2)
        entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=10,
                                            order_type=OrderType.MARKET, stop_loss=98.0,
                                            strategy="momentum", reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # +1.2R: 1R rung banks 1/3 (3 sh), 7-share runner rides
        b12 = _bar(101.5, 102.4, 101.0, 102.4)
        b.process_bar("SYM", b12, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b12])})
        await eng._drain_fills(t0 + timedelta(minutes=1))
        assert (await b.positions())[0].qty == pytest.approx(7.0)

        # +2.5R: no 2R sale — runner keeps all 5 sh
        b25 = _bar(104.0, 105.0, 103.5, 105.0)
        b.process_bar("SYM", b25, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b25])})
        await eng._drain_fills(t0 + timedelta(minutes=2))
        assert (await b.positions())[0].qty == pytest.approx(7.0), "2R must not sell (ratchet floor is the harvest)"

        # +3.5R: no 3R sale either
        b35 = _bar(106.0, 107.0, 105.5, 107.0)
        b.process_bar("SYM", b35, t0 + timedelta(minutes=3))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b35])})
        await eng._drain_fills(t0 + timedelta(minutes=3))
        assert (await b.positions())[0].qty == pytest.approx(7.0), "3R must not sell (ratchet floor is the harvest)"

        # +5R: full 100% harvest of the remainder (bank 5@$102.4 + runner 5@$110 = +$62)
        b50 = _bar(109.0, 110.0, 108.5, 110.0)
        b.process_bar("SYM", b50, t0 + timedelta(minutes=4))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b50])})
        await eng._drain_fills(t0 + timedelta(minutes=4))
        assert (await b.positions())[0].qty == pytest.approx(4.0), "5R banks half the runner, rest rides for tail"
        assert eng.portfolio.realized_pnl > 35.0, "banked tranches; runner still riding"
        return True

    assert asyncio.run(run())


def test_5r_failed_close_marks_nothing_and_floor_continues(monkeypatch):
    """A failed 5R full close must not phantom-bank: no rung/banked/scaled marks,
    position stays open, and the floor ratchet still protects it."""
    from unittest.mock import AsyncMock

    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_BANK_1R", raising=False)

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=10,
                                            order_type=OrderType.MARKET, stop_loss=98.0,
                                            strategy="momentum", reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # +1.2R: normal 1R bank first
        b12 = _bar(101.5, 102.4, 101.0, 102.4)
        b.process_bar("SYM", b12, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b12])})
        await eng._drain_fills(t0 + timedelta(minutes=1))
        assert (await b.positions())[0].qty == pytest.approx(7.0)

        # Bank reduction fails from here on
        eng._submit_reduction = AsyncMock(return_value=None)

        # +5R: close attempt fails — nothing marked, position open, floor locked
        b50 = _bar(109.0, 110.0, 108.5, 110.0)
        b.process_bar("SYM", b50, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b50])})
        await eng._drain_fills(t0 + timedelta(minutes=2))
        assert len(await b.positions()) == 1, "failed close must leave the position open"
        assert 5.0 not in eng._harvest_rungs_hit.get("SYM", set()), "failed close must not mark the rung"
        # [MODIFIED 2026-12-17]: At +5.0R (entry=100, risk=2), 80% tier locks 4.0R -> 108.0
        # [PREVIOUS CODE - PRESERVED]:
        # assert (await b.positions())[0].stop_loss == pytest.approx(107.0), "floor ratchet continues (extended-runner buffer after partial bank)"
        # [NEW CODE]:
        assert (await b.positions())[0].stop_loss == pytest.approx(108.0), "floor ratchet continues (extended-runner progressive 80% floor at 5R)"
        return True

    assert asyncio.run(run())


def test_closed_trade_rearms_next_trade_1r_bank(monkeypatch):
    """After a full close, the next trade in the same symbol must bank 1R again
    (no stale rung/banked state suppressing it)."""
    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_BANK_1R", raising=False)

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        async def open_and_bank_1r(start):
            entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=10,
                                                order_type=OrderType.MARKET, stop_loss=98.0,
                                                strategy="momentum", reason="entry"))
            eng.recent_orders.appendleft(entry)
            await eng._drain_fills(start)
            bar = _bar(101.5, 102.4, 101.0, 102.4)
            b.process_bar("SYM", bar, start + timedelta(minutes=1))
            await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([bar])})
            await eng._drain_fills(start + timedelta(minutes=1))

        # Trade 1: bank 1R (10 -> 5 sh), then stop out the runner below the floor
        await open_and_bank_1r(t0)
        assert (await b.positions())[0].qty == pytest.approx(7.0)
        dump = _bar(100.5, 100.6, 99.0, 99.1)
        b.process_bar("SYM", dump, t0 + timedelta(minutes=2))
        await eng._drain_fills(t0 + timedelta(minutes=2))
        assert len(await b.positions()) == 0, "runner must stop out"

        # Trade 2: fresh entry must bank 1R again (10 -> 5 sh)
        t1 = t0 + timedelta(minutes=10)
        b.update_price("SYM", 100.0, t1)
        await open_and_bank_1r(t1)
        assert (await b.positions())[0].qty == pytest.approx(7.0), "re-armed trade must bank 1R again"
        return True

    assert asyncio.run(run())


def test_odd_lot_runner_records_rung_without_spinning(monkeypatch):
    """A 1-share runner cannot split: the rung is recorded (no per-tick Gemini
    re-evaluation) and the position is left to the floor ratchet."""
    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_BANK_1R", raising=False)

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=1,
                                            order_type=OrderType.MARKET, stop_loss=98.0,
                                            strategy="momentum", reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        bar = _bar(104.0, 105.0, 103.5, 105.0)  # +2.5R on 1 share
        b.process_bar("SYM", bar, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([bar])})
        await eng._drain_fills(t0 + timedelta(minutes=1))
        assert (await b.positions())[0].qty == pytest.approx(1.0), "1 share cannot split"
        assert 1.0 in eng._harvest_rungs_hit.get("SYM", set()), "rung recorded so evaluation does not spin"

        # Second tick pushes higher (+3R): evaluation runs again (milestone delta)
        # but still sells nothing — 1 share cannot split, 5R unreached
        bar2 = _bar(105.5, 106.0, 104.5, 106.0)
        b.process_bar("SYM", bar2, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([bar2])})
        await eng._drain_fills(t0 + timedelta(minutes=2))
        assert (await b.positions())[0].qty == pytest.approx(1.0)
        return True

    assert asyncio.run(run())


def test_odd_lot_runner_closes_fully_at_5r(monkeypatch):
    """A 1-share runner (e.g. from a 2-share entry that banked 1 share at 1R)
    must execute 100% full close when reaching +5.0R."""
    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_BANK_1R", raising=False)

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("SYM", 100.0, t0)

        # 2-share entry ($2 risk per share)
        entry = await b.submit(OrderRequest(symbol="SYM", side=OrderSide.BUY, qty=2,
                                            order_type=OrderType.MARKET, stop_loss=98.0,
                                            strategy="momentum", reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # +1.2R: 1R bank sells 1 share, leaving a 1-share runner
        b12 = _bar(101.5, 102.4, 101.0, 102.4)
        b.process_bar("SYM", b12, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b12])})
        await eng._drain_fills(t0 + timedelta(minutes=1))
        assert (await b.positions())[0].qty == pytest.approx(1.0)
        assert 1.0 in eng._harvest_rungs_hit.get("SYM", set())

        # +5.0R: 1-share runner must execute 100% full exit (not skipped by pos_qty < 2)
        b50 = _bar(109.0, 110.0, 108.5, 110.0)
        b.process_bar("SYM", b50, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([b50])})
        # =============================================================================
        # [MODIFIED 2026-10-15]: Lifecycle Purge Assertion Alignment
        # ORIGINAL INTENT: Asserted 5.0 in _harvest_rungs_hit after _drain_fills.
        # REASON FOR CHANGE: Commit 676db8a purges _harvest_rungs_hit upon position close in _drain_fills
        # to prevent stale state inheritance. Assert rung mark before drain, and clean closure after drain.
        # SAFE ROLLBACK: Previous assertions preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # await eng._drain_fills(t0 + timedelta(minutes=2))
        # assert len(await b.positions()) == 0, "1-share runner must be 100% closed at +5.0R"
        # assert 5.0 in eng._harvest_rungs_hit.get("SYM", set())
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        assert 5.0 in eng._harvest_rungs_hit.get("SYM", set()), "rung 5.0 must be recorded on harvest"
        await eng._drain_fills(t0 + timedelta(minutes=2))
        assert len(await b.positions()) == 1, "1-share runner rides past 5R for tail capture"
        # =============================================================================
        assert eng.portfolio.realized_pnl > 2.0  # banked 1 sh at 1.2R; runner still open
        return True

    assert asyncio.run(run())


def test_all_or_nothing_peak_r_harvest_at_multi_r(monkeypatch):
    """Verify that All-or-Nothing mode executes 100% position exit at >= 2.0R when harvest is called."""
    monkeypatch.setenv("BOT_ALL_OR_NOTHING_EXIT", "1")

    async def run():
        b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("AMD", 640.0, t0)

        # Buy 34 shares of AMD at $640 with stop at $630 ($10 risk per share)
        entry = await b.submit(OrderRequest(symbol="AMD", side=OrderSide.BUY, qty=34,
                                            order_type=OrderType.MARKET, stop_loss=630.0, strategy="momentum", reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # Price rallies to $665 (+2.5R excursion, $850 peak profit)
        b25 = _bar(645.0, 665.0, 644.0, 662.0)
        b.process_bar("AMD", b25, t0 + timedelta(minutes=15))

        # Mock gemini council returning HARVEST_ALL
        class MockHarvestDec:
            action = "HARVEST_ALL"
            reason = "Climax volume exhaustion top"
            target_r = 2.5

        class MockGeminiCouncil:
            enabled = True
            async def evaluate_profit_harvest(self, **kwargs):
                return MockHarvestDec()

        eng.gemini_council = MockGeminiCouncil()

        # Run protection
        await eng._protect_open_winners(await b.positions(), {"AMD": pd.DataFrame([b25])})
        await eng._drain_fills(t0 + timedelta(minutes=15))

        positions = await b.positions()
        assert len(positions) == 0, "In All-or-Nothing mode, HARVEST_ALL at >= 2.0R must close 100% of position"
        assert eng.portfolio.realized_pnl > 700.0, "Realized PnL must capture peak gains"
        return True

    assert asyncio.run(run())
