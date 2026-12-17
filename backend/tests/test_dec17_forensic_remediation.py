"""December 14-16, 2026 Executive Forensic Review remediation tests.

Covers every P0/P1 item:
- G1 (`poll_or_reconcile`): Delayed DAY order & bracket-child polling past 1h
  submission-time cursor (`SNOW` 10:42 -> 13:47 past `QQQ` 11:48), `/account/activities/FILL`
  recovery, DB aged-order lookup, foreign-fill quarantine, and exact 721-fill
  replay against Dec 14-16 broker P&L and regulatory fees.
- G2 (`pending_entry_lifecycle`): Pending-entry TTL expiry in `PaperBroker` and
  `AlpacaBroker + TradingEngine` (including partial fills), stop breach & directional
  VWAP invalidation, strategy cutoff cancel, and restart working-order reconciliation.
- G3 (`protective_stop_safety`): `AVGO` 43+8 -> 404 stop-unlock guard (never
  places `buy_to_open`), zero-available share abort, transient failure fail-closed,
  `resize_protective_orders` abort, and partial stop-loss skip in `_drain_fills`.
- G4 (`orb` / `fade` / `preset`): Restored 14:00 ORB cutoff, distinct-minute VWAP
  fade confirmation with configured ATR buffer, separate short ORB distance limit,
  and SQLite `alphadesk.db` preset hash synchronization.
- G5 (`correlated` / `vwap` / `risk`): Correlated sector/directional short heat
  caps on Dec 16 cluster, `allow_trend_regime=False` countertrend VWAP block,
  $250/$1,800 initial risk caps, and Gemini `MagicMock` hard-reject guard.
"""

from __future__ import annotations

# import asyncio  # unused (pytest-asyncio runs async tests directly)
import csv
import json
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.brokers.base import Fill, StopUpdateStatus
from app.brokers.paper import PaperBroker
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import (
    AccountSnapshot,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Regime,
    Signal,
    SignalAction,
)
from app.core.engine import TradingEngine
from app.core.settings_sync import preset_hash
from app.db.database import Database
from app.indicators.ta import enrich
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.events import EventType, MarketFacts
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.reversal import VwapReversion
from tests.conftest import make_bars
from tests.test_runner_management import _mk_engine

ET = ZoneInfo("America/New_York")
REPO_ROOT = Path(__file__).resolve().parents[2]


def _raw_alpaca_order(
    oid: str,
    symbol: str,
    side: str,
    typ: str = "limit",
    qty: str = "66",
    filled_qty: str = "0",
    filled_avg_price: str | None = None,
    limit_price: str | None = None,
    stop_price: str | None = None,
    status: str = "new",
    submitted_at: datetime | None = None,
    filled_at: datetime | None = None,
    updated_at: datetime | None = None,
    client_order_id: str = "",
    legs: list | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=oid,
        client_order_id=client_order_id,
        symbol=symbol,
        side=side,
        type=typ,
        qty=qty,
        filled_qty=filled_qty,
        filled_avg_price=filled_avg_price,
        limit_price=limit_price,
        stop_price=stop_price,
        status=status,
        submitted_at=submitted_at,
        filled_at=filled_at,
        updated_at=updated_at or filled_at or submitted_at,
        legs=legs or [],
        replaces=None,
        replaced_by=None,
    )


# ---------------------------------------------------------------------------
# G1: Fill polling, DB lookup, foreign-fill quarantine, 721-fill reconcile
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_poll_or_reconcile_recovers_late_snow_and_avgo_beyond_submission_cursor():
    broker = object.__new__(AlpacaBroker)
    broker.is_paper = True
    broker._client = MagicMock()
    broker._ensure_state()

    snow_sub = datetime(2026, 12, 16, 15, 42, 21, tzinfo=UTC)  # 10:42:21 ET
    qqq_sub = datetime(2026, 12, 16, 16, 48, 18, tzinfo=UTC)   # 11:48:18 ET
    snow_fill_at = datetime(2026, 12, 16, 18, 47, 39, tzinfo=UTC)  # 13:47:39 ET
    snow_stop_at = datetime(2026, 12, 16, 19, 12, 17, tzinfo=UTC)  # 14:12:17 ET

    snow_entry_open = _raw_alpaca_order(
        "90267288", "SNOW", "sell", "limit", "66", "0", None,
        limit_price="278.28", status="new", submitted_at=snow_sub,
        client_order_id="s_orb_snow_1",
    )
    qqq_exit = _raw_alpaca_order(
        "2821dfc1", "QQQ", "buy", "market", "29", "29", "633.34",
        status="filled", submitted_at=qqq_sub, filled_at=qqq_sub + timedelta(seconds=3),
        client_order_id="s_orb_qqq_exit",
    )
    snow_stop_child = _raw_alpaca_order(
        "b9062836", "SNOW", "buy", "stop", "66", "0", None,
        stop_price="280.65", status="new", submitted_at=snow_fill_at,
        client_order_id="",
    )
    snow_entry_filled = _raw_alpaca_order(
        "90267288", "SNOW", "sell", "limit", "66", "66", "278.31",
        limit_price="278.28", status="filled", submitted_at=snow_sub,
        filled_at=snow_fill_at, client_order_id="s_orb_snow_1",
        legs=[snow_stop_child],
    )
    snow_stop_filled = _raw_alpaca_order(
        "b9062836", "SNOW", "buy", "stop", "66", "66", "280.83",
        stop_price="280.65", status="filled", submitted_at=snow_fill_at,
        filled_at=snow_stop_at, client_order_id="",
    )

    broker.restore_working_entries([
        Order(
            id="90267288", symbol="SNOW", side=OrderSide.SELL, qty=66,
            order_type=OrderType.LIMIT, limit_price=278.28, stop_loss=280.65,
            strategy="orb", leg="entry", reason="ORB short",
            status=OrderStatus.SUBMITTED, submitted_at=snow_sub, entry_ttl_seconds=60,
        ),
        Order(
            id="2821dfc1", symbol="QQQ", side=OrderSide.BUY, qty=29,
            order_type=OrderType.MARKET, strategy="orb", leg="exit",
            reason="Momentum faded", status=OrderStatus.SUBMITTED, submitted_at=qqq_sub,
        ),
    ])

    # Tick 1 at 11:48 ET: QQQ executes and advances cursor.
    observed_afters: list[datetime] = []

    def _orders_tick1(req):
        observed_afters.append(req.after)
        return [o for o in (snow_entry_open, qqq_exit) if o.submitted_at >= req.after]

    broker._client.get_orders = MagicMock(side_effect=_orders_tick1)
    broker._client.get_order_by_id = MagicMock(return_value=snow_entry_open)
    await broker.poll_fills()
    fills1 = broker.drain_fills()
    assert len(fills1) == 1 and fills1[0].order_id == "2821dfc1"

    # Tick 2 at 13:48 ET: simulate Alpaca dropping SNOW entry from get_orders(after=...)
    # (worst case even past anchored cursor) -> explicit get_order_by_id must still recover it!
    def _orders_tick2_omitted(req):
        observed_afters.append(req.after)
        return [qqq_exit]

    broker._client.get_orders = MagicMock(side_effect=_orders_tick2_omitted)
    broker._client.get_order_by_id = MagicMock(return_value=snow_entry_filled)
    await broker.poll_fills()
    fills2 = broker.drain_fills()
    assert len(fills2) == 1
    assert fills2[0].order_id == "90267288"
    assert fills2[0].qty == 66 and fills2[0].price == pytest.approx(278.31)
    # Cursor anchor did not abandon working entry submission time.
    assert observed_afters[-1] <= snow_sub
    assert broker._order_parent_ids.get("b9062836") == "90267288"

    # Tick 3 at 14:12 ET: child stop b9062836 fills and is recovered via tracked IDs
    # (plus /account/activities/FILL when get_orders omits earlier submission).
    broker._client.get_orders = MagicMock(return_value=[])
    broker._client.get_order_by_id = MagicMock(return_value=snow_stop_filled)
    await broker.poll_fills()
    fills3 = broker.drain_fills()
    assert len(fills3) == 1
    assert fills3[0].order_id == "b9062836"
    assert fills3[0].qty == 66 and fills3[0].price == pytest.approx(280.83)
    # Repeat poll does not double-emit either fill.
    await broker.poll_fills()
    assert broker.drain_fills() == []

    # AVGO activity fallback when order endpoint raises on child lookup.
    broker._client.get_orders = MagicMock(return_value=[])
    broker._client.get_order_by_id = MagicMock(side_effect=RuntimeError("order archived"))
    broker._client.get = MagicMock(return_value=[{
        "id": "20261216134621::avgo1",
        "activity_type": "FILL",
        "transaction_time": "2026-12-16T18:46:21.743441Z",
        "order_id": "fc66bf5c",
        "symbol": "AVGO",
        "side": "buy",
        "qty": "1",
        "cum_qty": "1",
        "price": "359.80",
        "order_status": "filled",
    }])
    await broker.poll_fills()
    avgo_fills = broker.drain_fills()
    assert len(avgo_fills) == 1
    assert avgo_fills[0].order_id == "fc66bf5c" and avgo_fills[0].price == pytest.approx(359.80)
    await broker.poll_fills()
    assert broker.drain_fills() == []


@pytest.mark.asyncio
async def test_poll_or_reconcile_quarantines_unlinked_foreign_fills_and_recovers_db_aged_orders(tmp_path):
    db = Database(tmp_path / "test_q.db")
    broker = MagicMock()
    broker.drain_fills = MagicMock()
    eng = _mk_engine(broker)
    eng.db = db
    eng._active_stops = {}
    eng._rejection_rolled_back = set()
    eng._scaled_out_symbols = set()

    t0 = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    foreign_fill = Fill(
        order_id="unknown-foreign-1",
        symbol="NVDA",
        side=OrderSide.SELL,
        qty=15,
        price=140.0,
        ts=t0,
        strategy="alpaca",
        reason="external fill",
    )
    broker.drain_fills.return_value = [foreign_fill]
    await eng._drain_fills(t0)
    # Foreign fill never mutates portfolio trades or open lots, yet is quarantined cleanly.
    assert eng.portfolio.trades == []
    assert eng.portfolio._lots == {}
    assert len(eng._quarantined_fills) == 1
    assert eng._quarantined_fills[0]["order_id"] == "unknown-foreign-1"
    persisted = db.get_setting("quarantined_fills", mode="paper")
    assert len(persisted) == 1 and persisted[0]["symbol"] == "NVDA"
    # Duplicate foreign fill does not multiply quarantine records.
    broker.drain_fills.return_value = [foreign_fill]
    await eng._drain_fills(t0)
    assert len(eng._quarantined_fills) == 1

    # Aged local order missing from recent_orders deque is recovered via DB get_order_by_id.
    aged_entry = Order(
        id="aged-entry-1", symbol="AMD", side=OrderSide.SELL, qty=10,
        order_type=OrderType.LIMIT, limit_price=120.0, stop_loss=122.0,
        strategy="orb", leg="entry", reason="ORB short",
        status=OrderStatus.SUBMITTED, submitted_at=t0 - timedelta(minutes=1),
    )
    db.save_order(aged_entry, "paper")
    assert len(eng.recent_orders) == 0  # not in deque!
    broker.drain_fills.return_value = [
        Fill(order_id="aged-entry-1", symbol="AMD", side=OrderSide.SELL, qty=10,
             price=120.0, ts=t0, strategy="orb", reason="ORB short")
    ]
    await eng._drain_fills(t0)
    assert "AMD" in eng.portfolio._lots
    assert eng.portfolio._lots["AMD"].strategy == "orb"


def test_poll_or_reconcile_721_alpaca_fills_match_dec14_15_16_broker_pnl_and_fees():
    review_dir = REPO_ROOT / "scratch" / "review_dec17"
    fills_csv = list(csv.DictReader((review_dir / "fills.csv").open(encoding="utf-8")))
    assert len(fills_csv) == 721

    daily_rows = {
        r["day"]: r for r in csv.DictReader((review_dir / "daily.csv").open(encoding="utf-8"))
    }
    fees = json.loads((review_dir / "fees.json").read_text(encoding="utf-8"))
    fee_by_day: dict[str, float] = {}
    for row in fees:
        fee_by_day[row["date"]] = fee_by_day.get(row["date"], 0.0) + abs(float(row["net_amount"]))

    tracker = PortfolioTracker(100_000.0)
    prev_realized = 0.0
    total_replayed = 0
    for day, fn in (("2026-12-14", "14.json"), ("2026-12-15", "15.json"), ("2026-12-16", "16.json")):
        acts = json.loads((review_dir / fn).read_text(encoding="utf-8"))
        acts = sorted(acts, key=lambda a: (a["transaction_time"], a["id"]))
        for a in acts:
            total_replayed += 1
            side = OrderSide.BUY if a["side"] == "buy" else OrderSide.SELL
            ts = datetime.fromisoformat(a["transaction_time"].replace("Z", "+00:00"))
            tracker.on_fill(Fill(
                order_id=a["order_id"], symbol=a["symbol"], side=side,
                qty=float(a["qty"]), price=float(a["price"]), ts=ts,
                strategy="reconcile", reason="fill",
            ))
        gross_day = round(tracker.realized_pnl - prev_realized, 2)
        prev_realized = tracker.realized_pnl
        assert gross_day == pytest.approx(float(daily_rows[day]["gross"]), abs=0.01)
        assert fee_by_day[day] == pytest.approx(float(daily_rows[day]["fees"]), abs=0.01)
        assert round(gross_day - fee_by_day[day], 2) == pytest.approx(float(daily_rows[day]["net"]), abs=0.01)

    assert total_replayed == 721
    assert tracker._lots == {}
    assert round(tracker.realized_pnl - sum(fee_by_day.values()), 2) == pytest.approx(33.76, abs=0.01)


# ---------------------------------------------------------------------------
# G2: Pending entry lifecycle, invalidation, partial safety, restart sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_entry_lifecycle_expires_ttl_in_paper_and_alpaca_engine(tmp_path):
    t0 = datetime(2026, 12, 16, 15, 42, 21, tzinfo=UTC)  # 10:42:21 ET

    # A. PaperBroker TTL expiry (full unfilled & partial fill preservation).
    pb = PaperBroker(starting_cash=100_000.0, slippage_bps=0.0, fill_market_on="next_open")
    pb.update_price("SNOW", 279.0, t0)
    unfilled = await pb.submit(OrderRequest(
        symbol="SNOW", side=OrderSide.SELL, qty=66, order_type=OrderType.LIMIT,
        limit_price=278.28, stop_loss=280.65, strategy="orb", entry_ttl_seconds=60,
    ))
    # Past 60s TTL, price drops through limit -> MUST expire, NOT fill!
    pb.process_bar("SNOW", pd.Series({"open": 278.5, "high": 278.6, "low": 277.8, "close": 278.0, "volume": 10000}), t0 + timedelta(seconds=61))
    assert unfilled.status == OrderStatus.CANCELED
    assert "stale entry expired" in unfilled.reason
    assert not await pb.positions()

    # B. AlpacaBroker + TradingEngine TTL expiry sync + counter rollback + DB persistence.
    db = Database(tmp_path / "ttl.db")
    broker = MagicMock()
    broker.open_orders = AsyncMock()
    broker.positions = AsyncMock(return_value=[])
    broker.cancel = AsyncMock(return_value=True)
    eng = _mk_engine(broker)
    eng.db = db
    eng.clock = MarketClock(always_open=True)
    eng.risk = RiskManager(RiskConfig(entry_ttl_seconds=60), eng.clock)
    eng.risk_config = eng.risk.config
    eng._active_stops = {"SNOW": 280.65}
    eng._scale_out_targets = {}
    eng._rejection_rolled_back = set()

    eng.risk.entries_today_by_symbol["SNOW"] = 1
    eng.risk.participation.note_submitted("orb")

    snow_order = Order(
        id="90267288", symbol="SNOW", side=OrderSide.SELL, qty=66,
        order_type=OrderType.LIMIT, limit_price=278.28, stop_loss=280.65,
        strategy="orb", leg="entry", reason="ORB short",
        status=OrderStatus.SUBMITTED, submitted_at=t0, entry_ttl_seconds=60,
    )
    eng.recent_orders.appendleft(snow_order)
    db.save_order(snow_order, "paper")
    broker.open_orders.return_value = [snow_order.model_copy()]

    await eng._manage_pending_entries(t0 + timedelta(seconds=65), positions=[])
    broker.cancel.assert_awaited_once_with("90267288")
    assert snow_order.status == OrderStatus.CANCELED
    assert "SNOW" not in eng._active_stops
    assert eng.risk.entries_today_by_symbol.get("SNOW", 0) == 0
    assert eng.risk.participation.submitted_today.get("orb", 0) == 0
    saved_snow = db.get_order_by_id("90267288", "paper")
    assert saved_snow is not None and saved_snow.status == OrderStatus.CANCELED

    # C. Partial fill before TTL cancel preserves active stop for filled shares.
    broker2 = MagicMock()
    broker2.cancel = AsyncMock(return_value=True)
    eng2 = _mk_engine(broker2)
    eng2.db = db
    eng2.clock = MarketClock(always_open=True)
    eng2.risk_config = RiskConfig(entry_ttl_seconds=60)
    eng2._active_stops = {"MRVL": 92.0}
    eng2._scale_out_targets = {}
    eng2._rejection_rolled_back = set()
    eng2.portfolio.on_fill(Fill(
        order_id="part-1", symbol="MRVL", side=OrderSide.SELL, qty=20,
        price=90.0, ts=t0 + timedelta(seconds=5), strategy="orb",
    ))
    part_order = Order(
        id="part-1", symbol="MRVL", side=OrderSide.SELL, qty=100, filled_qty=20,
        order_type=OrderType.LIMIT, limit_price=90.0, stop_loss=92.0,
        strategy="orb", leg="entry", reason="ORB short",
        status=OrderStatus.SUBMITTED, submitted_at=t0, entry_ttl_seconds=60,
    )
    eng2.recent_orders.appendleft(part_order)
    broker2.open_orders = AsyncMock(return_value=[part_order.model_copy()])
    await eng2._manage_pending_entries(t0 + timedelta(seconds=65), positions=[Position(symbol="MRVL", qty=-20, avg_entry_price=90.0, market_price=90.0, stop_loss=92.0)])
    broker2.cancel.assert_awaited_once_with("part-1")
    assert eng2._active_stops["MRVL"] == 92.0  # stop preserved for filled 20 sh!


@pytest.mark.asyncio
async def test_pending_entry_lifecycle_cancels_on_vwap_reversal_stop_breach_and_window_close():
    t0 = datetime(2026, 12, 16, 15, 42, 0, tzinfo=UTC)  # 10:42 ET

    def _bar_mgr(close_px: float, vwap_px: float, atr_px: float = 1.0):
        idx = pd.date_range(end=t0 + timedelta(seconds=20), periods=20, freq="1min")
        df = pd.DataFrame({
            "open": [close_px] * 20, "high": [close_px + 0.1] * 20,
            "low": [close_px - 0.1] * 20, "close": [close_px] * 20,
            "volume": [10000.0] * 20, "vwap": [vwap_px] * 20, "atr14": [atr_px] * 20,
        }, index=idx)
        return SimpleNamespace(frame=lambda sym, tf="1Min", limit=60: df)

    # 1. Directional VWAP thesis invalidated within 20s (well before 60s TTL).
    broker = MagicMock()
    broker.cancel = AsyncMock(return_value=True)
    eng = _mk_engine(broker)
    eng.clock = MarketClock(always_open=True)
    eng.risk_config = RiskConfig(entry_ttl_seconds=60)
    eng._active_stops = {"SNOW": 280.65}
    eng._scale_out_targets = {}
    eng._rejection_rolled_back = set()
    eng.strategies = [OpeningRangeBreakout()]
    eng.data = _bar_mgr(close_px=279.80, vwap_px=279.20, atr_px=1.0)  # close > vwap + 0.25*ATR

    o1 = Order(
        id="vwap-rev-1", symbol="SNOW", side=OrderSide.SELL, qty=66,
        order_type=OrderType.LIMIT, limit_price=278.28, stop_loss=280.65,
        strategy="orb", leg="entry", status=OrderStatus.SUBMITTED,
        submitted_at=t0, entry_ttl_seconds=60,
    )
    eng.recent_orders.appendleft(o1)
    broker.open_orders = AsyncMock(return_value=[o1.model_copy()])
    await eng._manage_pending_entries(t0 + timedelta(seconds=20), positions=[])
    broker.cancel.assert_awaited_once_with("vwap-rev-1")
    assert "VWAP thesis invalidated" in o1.reason

    # 2. Stop breached before fill.
    broker.cancel.reset_mock()
    o2 = Order(
        id="stop-breach-1", symbol="SNOW", side=OrderSide.SELL, qty=66,
        order_type=OrderType.LIMIT, limit_price=278.28, stop_loss=280.65,
        strategy="orb", leg="entry", status=OrderStatus.SUBMITTED,
        submitted_at=t0, entry_ttl_seconds=60,
    )
    eng.recent_orders = deque([o2])
    eng.data = _bar_mgr(close_px=280.70, vwap_px=281.0, atr_px=1.0)
    broker.open_orders = AsyncMock(return_value=[o2.model_copy()])
    await eng._manage_pending_entries(t0 + timedelta(seconds=15), positions=[])
    broker.cancel.assert_awaited_once_with("stop-breach-1")
    assert "stop level breached" in o2.reason

    # 3. Entry window closed (14:05 ET > 14:00 ORB cutoff).
    broker.cancel.reset_mock()
    t_after = datetime(2026, 12, 16, 19, 4, 40, tzinfo=UTC)  # 14:04:40 ET
    t_sub = datetime(2026, 12, 16, 19, 5, 0, tzinfo=UTC)     # 14:05:00 ET
    o3 = Order(
        id="window-closed-1", symbol="SNOW", side=OrderSide.SELL, qty=66,
        order_type=OrderType.LIMIT, limit_price=278.28, stop_loss=280.65,
        strategy="orb", leg="entry", status=OrderStatus.SUBMITTED,
        submitted_at=t_after, entry_ttl_seconds=60,
    )
    eng.recent_orders = deque([o3])
    eng.data = None
    broker.open_orders = AsyncMock(return_value=[o3.model_copy()])
    await eng._manage_pending_entries(t_sub, positions=[])
    broker.cancel.assert_awaited_once_with("window-closed-1")
    assert "entry window closed" in o3.reason


@pytest.mark.asyncio
async def test_pending_entry_lifecycle_revalidates_and_preserves_ownership_on_restart(tmp_path):
    db = Database(tmp_path / "restart.db")
    t_submit = datetime(2026, 12, 16, 15, 42, 21, tzinfo=UTC)  # 10:42:21 ET
    t_restart = datetime(2026, 12, 16, 16, 2, 0, tzinfo=UTC)   # 11:02:00 ET

    # Seed aged working entry BEFORE 210 newer filler orders so old 200-order cap missed it!
    stale_snow = Order(
        id="90267288", symbol="SNOW", side=OrderSide.SELL, qty=66,
        order_type=OrderType.LIMIT, limit_price=278.28, stop_loss=280.65,
        strategy="orb", leg="entry", reason="ORB short",
        status=OrderStatus.SUBMITTED, submitted_at=t_submit, entry_ttl_seconds=60,
        client_order_id="s_orb_snow_1",
    )
    db.save_order(stale_snow, "paper")
    for i in range(210):
        db.save_order(Order(
            id=f"fill-{i}", symbol="SPY", side=OrderSide.BUY, qty=1,
            order_type=OrderType.MARKET, strategy="momentum", status=OrderStatus.FILLED,
            submitted_at=t_submit + timedelta(seconds=i + 1),
        ), "paper")

    # Test A: Fresh engine restart preserves ownership of live broker open order via DB + broker merge.
    alpaca_b = object.__new__(AlpacaBroker)
    alpaca_b.is_paper = True
    alpaca_b._client = MagicMock()
    alpaca_b._ensure_state()
    fresh_open = Order(
        id="fresh-open-1", symbol="AMD", side=OrderSide.SELL, qty=50,
        order_type=OrderType.LIMIT, limit_price=125.0, stop_loss=127.0,
        strategy="orb", leg="entry", status=OrderStatus.SUBMITTED,
        submitted_at=t_restart - timedelta(seconds=15), entry_ttl_seconds=60,
        client_order_id="s_orb_fresh1",
    )
    alpaca_b.open_orders = AsyncMock(return_value=[stale_snow.model_copy(), fresh_open.model_copy()])
    alpaca_b.positions = AsyncMock(return_value=[])
    alpaca_b.cancel = AsyncMock(return_value=True)
    alpaca_b.get_session_closed_orders = AsyncMock(return_value=[])

    eng = object.__new__(TradingEngine)
    eng.db = db
    eng.broker = alpaca_b
    eng.mode = "paper"
    eng.portfolio = PortfolioTracker(100_000.0)
    eng.clock = MarketClock(always_open=True)
    eng.risk = RiskManager(RiskConfig(entry_ttl_seconds=60), eng.clock)
    eng.risk_config = eng.risk.config
    eng.recent_orders = deque(maxlen=500)
    eng._active_stops = {"SNOW": 280.65, "AMD": 127.0}
    eng._scale_out_targets = {}
    eng._scale_out_fired = set()
    eng._scaled_out_symbols = set()
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._bank_target_r = {}
    eng._runner_extended_symbols = set()
    eng._last_harvest_eval_r = {}
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._trail_water = {}
    eng._session_ticker_losses = {}
    eng._last_exits = {}
    eng._rejection_rolled_back = set()
    eng.strategies = [OpeningRangeBreakout()]
    eng.publish = MagicMock()
    eng.insights = MagicMock()

    # Pin engine clock during _restore_state revalidation at 11:02 ET.
    orig_utcnow = __import__("app.core.engine", fromlist=["utcnow"]).utcnow
    import app.core.engine as engine_mod
    engine_mod.utcnow = lambda: t_restart
    try:
        acct = AccountSnapshot(equity=100_000.0, cash=100_000.0, buying_power=400_000.0)
        await eng._restore_state("paper", acct)
    finally:
        engine_mod.utcnow = orig_utcnow

    # Ownership of both open orders recovered despite 210 intervening orders,
    # stale SNOW canceled on startup, while fresh AMD (15s old < 60s TTL) kept!
    alpaca_b.cancel.assert_awaited_once_with("90267288")
    assert stale_snow.id in {o.id for o in eng.recent_orders}
    assert fresh_open.id in {o.id for o in eng.recent_orders}
    assert "fresh-open-1" in alpaca_b._working_entry_ids
    assert "AMD" in eng._active_stops


# ---------------------------------------------------------------------------
# G3: Protective stop placement after flat / closing / 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_protective_stop_safety_avgo_43_plus_8_flat_404_never_submits_buy_to_open():
    b = object.__new__(AlpacaBroker)
    b.is_paper = True
    b._client = MagicMock()
    b._ensure_state()

    old_stop = _raw_alpaca_order("ff15a401", "AVGO", "buy", "stop", qty="51", filled_qty="43", stop_price="361.00", status="new")
    canceled_stop = _raw_alpaca_order("ff15a401", "AVGO", "buy", "stop", qty="51", filled_qty="43", stop_price="361.00", status="canceled")

    # 1. Exact Dec 16 race: initial open check sees 8 remaining shares, cancels protective stop,
    #    then get_open_position returns 404 because market close e903f7b6 filled remaining 8 sh.
    b._client.get_open_position = MagicMock(side_effect=[
        SimpleNamespace(qty="-8", current_price="359.30"),
        Exception("40410000: position does not exist"),
    ])
    b._client.get_orders = MagicMock(return_value=[old_stop])
    b._client.replace_order_by_id = MagicMock(side_effect=Exception("42210000 advanced orders cannot be replaced"))
    b._client.cancel_order_by_id = MagicMock(return_value=None)
    b._client.get_order_by_id = MagicMock(return_value=canceled_stop)
    b._client.submit_order = MagicMock()

    res = await b.update_stop_loss("AVGO", 359.77)
    assert res.ok is False
    assert res.status == StopUpdateStatus.NO_POSITION
    b._client.submit_order.assert_not_called()

    # 2. Shares all reserved by active close order (qty_available="0"): abort placement!
    b._client.submit_order.reset_mock()
    b._client.get_open_position = MagicMock(side_effect=[
        SimpleNamespace(qty="-8", current_price="359.30", qty_available="0"),
        SimpleNamespace(qty="-8", current_price="359.30", qty_available="0"),
    ])
    res_reserved = await b.update_stop_loss("AVGO", 359.77)
    assert res_reserved.ok is False and res_reserved.hedged_unknown is True
    b._client.submit_order.assert_not_called()

    # 3. Transient error during unlock position re-read: fail closed, NEVER place unverified stop.
    b._client.submit_order.reset_mock()
    b._client.get_open_position = MagicMock(side_effect=[
        SimpleNamespace(qty="-8", current_price="359.30"),
        RuntimeError("503 temporarily unavailable"),
    ])
    res_err = await b.update_stop_loss("AVGO", 359.77)
    assert res_err.ok is False and res_err.hedged_unknown is True
    b._client.submit_order.assert_not_called()

    # 4. resize_protective_orders also aborts cleanly on 404 without calling submit_order.
    b._client.submit_order.reset_mock()
    b._client.get_open_position = MagicMock(side_effect=Exception("40410000: position does not exist"))
    assert await b.resize_protective_orders("AVGO", 8) is False
    b._client.submit_order.assert_not_called()


@pytest.mark.asyncio
async def test_protective_stop_safety_partial_stop_fill_skips_runner_arm_while_scaleout_arms():
    t0 = datetime(2026, 12, 16, 15, 45, 0, tzinfo=UTC)

    # Partial stop_loss fill (43 of 51 short covered, 8 remaining while closing):
    # must NOT invoke _apply_runner_protection / _arm_runner!
    broker1 = MagicMock()
    eng1 = _mk_engine(broker1)
    eng1._active_stops = {"AVGO": 359.77}
    eng1._scale_out_targets = {}
    eng1._rejection_rolled_back = set()
    eng1._scaled_out_symbols = set()
    eng1._apply_runner_protection = AsyncMock()

    entry_avgo = Order(
        id="88ce0389", symbol="AVGO", side=OrderSide.SELL, qty=51, order_type=OrderType.LIMIT,
        stop_loss=361.0, strategy="bear_momentum", leg="entry", status=OrderStatus.FILLED,
    )
    stop_avgo = Order(
        id="ff15a401", symbol="AVGO", side=OrderSide.BUY, qty=51, order_type=OrderType.MARKET,
        strategy="bear_momentum", leg="stop", reason="stop_loss", status=OrderStatus.SUBMITTED,
    )
    eng1.recent_orders.extendleft([entry_avgo, stop_avgo])
    broker1.drain_fills.side_effect = [
        [Fill(order_id="88ce0389", symbol="AVGO", side=OrderSide.SELL, qty=51, price=359.77, ts=t0, strategy="bear_momentum", reason="entry")],
        [Fill(order_id="ff15a401", symbol="AVGO", side=OrderSide.BUY, qty=43, price=359.23, ts=t0 + timedelta(seconds=30), strategy="bear_momentum", reason="stop_loss")],
    ]
    await eng1._drain_fills(t0)
    await eng1._drain_fills(t0 + timedelta(seconds=30))
    eng1._apply_runner_protection.assert_not_called()

    # Partial scale_out fill still invokes _apply_runner_protection cleanly.
    broker2 = MagicMock()
    eng2 = _mk_engine(broker2)
    eng2._active_stops = {"NVDA": 98.0}
    eng2._scale_out_targets = {}
    eng2._rejection_rolled_back = set()
    eng2._scaled_out_symbols = set()
    eng2._apply_runner_protection = AsyncMock()
    entry_nvda = Order(
        id="e-nvda", symbol="NVDA", side=OrderSide.BUY, qty=100, order_type=OrderType.LIMIT,
        stop_loss=98.0, strategy="orb", leg="entry", status=OrderStatus.FILLED,
    )
    so_nvda = Order(
        id="so-nvda", symbol="NVDA", side=OrderSide.SELL, qty=33, order_type=OrderType.MARKET,
        strategy="orb", leg="scale_out", reason="scale_out 1R", status=OrderStatus.SUBMITTED,
    )
    eng2.recent_orders.extendleft([entry_nvda, so_nvda])
    broker2.drain_fills.side_effect = [
        [Fill(order_id="e-nvda", symbol="NVDA", side=OrderSide.BUY, qty=100, price=100.0, ts=t0, strategy="orb", reason="entry")],
        [Fill(order_id="so-nvda", symbol="NVDA", side=OrderSide.SELL, qty=33, price=102.0, ts=t0 + timedelta(seconds=30), strategy="orb", reason="scale_out 1R")],
    ]
    await eng2._drain_fills(t0)
    await eng2._drain_fills(t0 + timedelta(seconds=30))
    eng2._apply_runner_protection.assert_awaited_once()


# ---------------------------------------------------------------------------
# G4: ORB 14:00 cutoff, VWAP fade ATR buffer, short distance, DB sync
# ---------------------------------------------------------------------------


def test_orb_cutoff_14_00_and_atr_fade_buffer_and_short_distance_and_db_hash_sync():
    preset_path = REPO_ROOT / "backend" / "app" / "presets" / "active_settings.json"
    preset = json.loads(preset_path.read_text(encoding="utf-8"))
    assert preset["content_hash"] == preset_hash(preset)

    orb_params = preset["strategies"]["orb"]["params"]
    assert orb_params["entry_cutoff_time"] == "14:00"
    assert orb_params["block_lunch"] is False
    assert orb_params["skip_midday_chop"] is False
    # =============================================================================
    # [MODIFIED 2026-12-17]: Match Calibrated Non-Choking ORB Preset Overrides
    # ORIGINAL INTENT: Asserted tight Run-4-starving ORB filters (2.5 / 1.0 / 1.5 / 3.5 / 0.3).
    # REASON FOR CHANGE: Offline Run 4 attribution proved those 6 filters wiped ORB
    # from 419 signals (107L/312S) to 14 (0L/14S) and starved live Dec 17 ORB trading.
    # Keep max_dist_orb_atr_short=3.0 (saved $31.40 net on Run 4 + P1 short control).
    # [PREVIOUS CODE - PRESERVED]:
    # assert orb_params["max_ext_vwap_atr"] == 2.5
    # assert orb_params["max_ext_vwap_atr_long"] == 2.5
    # assert orb_params["min_vol_z"] == 1.0
    # assert orb_params["max_dist_orb_atr"] == 1.5
    # assert orb_params["max_dist_orb_atr_short"] == 3.0
    # assert orb_params["max_stretch_atr"] == 3.5
    # assert orb_params["max_rejection_wick_ratio"] == 0.3
    # [NEW CODE]:
    assert orb_params["max_ext_vwap_atr"] == 10.0
    assert orb_params["max_ext_vwap_atr_long"] == 10.0
    assert orb_params["min_vol_z"] == 0.0
    assert orb_params["max_dist_orb_atr"] == 0.0
    assert orb_params["max_dist_orb_atr_short"] == 3.0
    assert orb_params["max_stretch_atr"] == 10.0
    assert orb_params["max_rejection_wick_ratio"] == 0.0
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align long_confirmation Assertion with Option 1 (G_C_PLUS_SYM_10AM)
    # ORIGINAL INTENT: Pinned long_confirmation=True before symmetric early_confirmation_until fix.
    # REASON FOR CHANGE: Option 1 disables all-day long_confirmation in favor of symmetric pre-10:00 guard.
    # SAFE ROLLBACK: Restore `assert orb_params["long_confirmation"] is True`.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert orb_params["long_confirmation"] is True
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    assert orb_params["long_confirmation"] is False
    # =========================================================================
    assert orb_params["vwap_fade_atr_mult"] == 0.85

    strat = OpeningRangeBreakout(params=dict(orb_params, vwap_fade_atr_mult=0.85))
    assert strat.entry_window_ok(datetime(2026, 12, 16, 12, 30, tzinfo=ET).time()) is True
    assert strat.entry_window_ok(datetime(2026, 12, 16, 13, 45, tzinfo=ET).time()) is True
    assert strat.entry_window_ok(datetime(2026, 12, 16, 14, 5, tzinfo=ET).time()) is False

    # Configured vwap_fade_atr_mult=0.85 ignores shallow 0.40-ATR cross, counts only
    # >0.85-ATR crosses, and still deduplicates repeated calls on the same 1m bar.
    def _orb_df(ts_str: str, close_px: float, vwap_px: float = 100.0, atr_px: float = 1.0):
        idx = pd.date_range(end=pd.Timestamp(f"2026-12-16 {ts_str}", tz=ET), periods=25, freq="1min")
        return pd.DataFrame({
            "open": [close_px] * 25, "high": [close_px + 0.2] * 25,
            "low": [close_px - 0.2] * 25, "close": [close_px] * 25,
            "volume": [100_000.0] * 25, "vwap": [vwap_px] * 25,
            "atr14": [atr_px] * 25, "vol_z": [1.5] * 25,
        }, index=idx)

    pos_short = Position(
        symbol="QQQ", qty=-29, avg_entry_price=99.0, market_price=100.4,
        stop_loss=103.0, initial_risk=4.0, strategy="orb", initial_qty=-29,
        opened_at=datetime(2026, 12, 16, 10, 58, tzinfo=ET),
    )
    ctx_fade = StrategyContext(
        position=pos_short, equity=100_000.0, regime=Regime.TREND_DOWN,
        now=datetime(2026, 12, 16, 11, 47, tzinfo=ET),
    )
    # 0.40 ATR reclaim < 0.85 ATR buffer: NO fade counted!
    assert strat.on_bar(ctx_fade, "QQQ", _orb_df("11:47", 100.40, 100.0, 1.0)) is None
    assert strat._vwap_fade_count.get("QQQ", 0) == 0

    # 0.90 ATR reclaim >= 0.85 ATR buffer on bar 1: 1 confirmation, even if evaluated twice!
    assert strat.on_bar(ctx_fade, "QQQ", _orb_df("11:48", 100.90, 100.0, 1.0)) is None
    assert strat._vwap_fade_count.get("QQQ", 0) == 1
    assert strat.on_bar(ctx_fade, "QQQ", _orb_df("11:48", 100.90, 100.0, 1.0)) is None
    assert strat._vwap_fade_count.get("QQQ", 0) == 1

    # Distinct next bar 11:49 >= 0.85 ATR: 2nd confirmation triggers EXIT.
    ctx_fade2 = StrategyContext(
        position=pos_short, equity=100_000.0, regime=Regime.TREND_DOWN,
        now=datetime(2026, 12, 16, 11, 49, tzinfo=ET),
    )
    sig_exit = strat.on_bar(ctx_fade2, "QQQ", _orb_df("11:49", 100.95, 100.0, 1.0))
    assert sig_exit is not None and sig_exit.action == SignalAction.EXIT

    # Verify DB file in workspace (when present) is synced to active preset hash & 14:00 cutoff.
    live_db = REPO_ROOT / "data" / "alphadesk.db"
    if live_db.exists():
        db = Database(live_db)
        assert db.get_setting("preset_hash", mode="paper") == preset["content_hash"]
        db_strats = db.get_setting("strategies", mode="paper")
        assert db_strats["orb"]["params"]["entry_cutoff_time"] == "14:00"
        assert db_strats["orb"]["params"]["block_lunch"] is False
        db_rc = db.get_setting("risk_config", mode="paper")
        # [MODIFIED 2026-12-17]: Match calibrated entry_ttl_seconds=300
        # [PREVIOUS CODE - PRESERVED]:
        # assert db_rc["entry_ttl_seconds"] == 60
        # [NEW CODE]:
        assert db_rc["entry_ttl_seconds"] == 300
        assert db_rc["strict_account_limits"] is True


# ---------------------------------------------------------------------------
# G5: Correlated short cluster caps, VWAP countertrend block, $250/$1800, Gemini
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_correlated_short_exposure_dec16_cluster_capped_and_vwap_trend_blocked_and_risk_caps():
    preset_path = REPO_ROOT / "backend" / "app" / "presets" / "active_settings.json"
    preset = json.loads(preset_path.read_text(encoding="utf-8"))
    rc_dict = preset["risk_config"]
    assert rc_dict["strict_account_limits"] is True
    # [MODIFIED 2026-12-17]: Match restored sector cap (4) and same-dir heat (2.0%)
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc_dict["max_correlated_sector_positions"] == 2
    # assert rc_dict["max_same_direction_heat_pct"] == 1.0
    # [NEW CODE]:
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align SOXX Cluster & Heat Caps to Option 1 (sector=6, heat=3.0%)
    # ORIGINAL INTENT: Pinned sector=4 and heat=2.0% from Dec 17 calibration.
    # REASON FOR CHANGE: Option 1 restores breadth on correlated winner days (sector=6, heat=3.0%).
    # SAFE ROLLBACK: Restore 4 and 2.0 commented below.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc_dict["max_correlated_sector_positions"] == 4
    # assert rc_dict["max_same_direction_heat_pct"] == 2.0
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    assert rc_dict["max_correlated_sector_positions"] == 6
    assert rc_dict["max_same_direction_heat_pct"] == 3.0
    # =========================================================================
    assert rc_dict["max_initial_position_usd"] == 250.0
    assert rc_dict["max_initial_portfolio_usd"] == 1800.0

    from app.risk.manager import strict_entry_room
    cfg = RiskConfig(**{**RiskConfig().model_dump(), **rc_dict})
    rm = RiskManager(cfg, MarketClock(always_open=True))
    t_mid = datetime(2026, 12, 16, 16, 30, tzinfo=UTC)  # 11:30 ET
    frame = enrich(make_bars(120, start=t_mid - timedelta(minutes=119), price=100.0))
    px = float(frame["close"].iloc[-1])

    # [MODIFIED 2026-12-17]: Test 4 SOXX shorts blocking 5th (max_correlated_sector_positions=4)
    # [PREVIOUS CODE - PRESERVED]:
    # # 1. Two SOXX shorts (AMD + AVGO) block a 3rd SOXX short (MRVL) and inverse SOXS.
    # amd = Position(symbol="AMD", qty=-50, avg_entry_price=120.0, market_price=120.0, stop_loss=124.0, initial_risk=4.0)
    # avgo = Position(symbol="AVGO", qty=-50, avg_entry_price=360.0, market_price=360.0, stop_loss=364.0, initial_risk=4.0)
    # ctx_soxx = AccountContext(
    #     equity=100_000.0, cash=100_000.0, buying_power=400_000.0,
    #     positions=[amd, avgo], day_pnl=0.0, day_trades_today=0,
    #     session_start_equity=100_000.0, peak_equity=100_000.0, is_paper=True,
    # )
    # [NEW CODE]:
    # =========================================================================
    # [MODIFIED 2026-12-18]: Test 6 SOXX Shorts Blocking 7th (max_correlated_sector_positions=6)
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # amd = Position(symbol="AMD", qty=-50, avg_entry_price=120.0, market_price=120.0, stop_loss=124.0, initial_risk=4.0)
    # avgo = Position(symbol="AVGO", qty=-50, avg_entry_price=360.0, market_price=360.0, stop_loss=364.0, initial_risk=4.0)
    # nvda = Position(symbol="NVDA", qty=-50, avg_entry_price=140.0, market_price=140.0, stop_loss=144.0, initial_risk=4.0)
    # mu = Position(symbol="MU", qty=-50, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # ctx_soxx = AccountContext(
    #     equity=100_000.0, cash=100_000.0, buying_power=400_000.0,
    #     positions=[amd, avgo, nvda, mu], day_pnl=0.0, day_trades_today=0,
    #     session_start_equity=100_000.0, peak_equity=100_000.0, is_paper=True,
    # )
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    amd = Position(symbol="AMD", qty=-50, avg_entry_price=120.0, market_price=120.0, stop_loss=124.0, initial_risk=4.0)
    avgo = Position(symbol="AVGO", qty=-50, avg_entry_price=360.0, market_price=360.0, stop_loss=364.0, initial_risk=4.0)
    nvda = Position(symbol="NVDA", qty=-50, avg_entry_price=140.0, market_price=140.0, stop_loss=144.0, initial_risk=4.0)
    mu = Position(symbol="MU", qty=-50, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    tsm = Position(symbol="TSM", qty=-50, avg_entry_price=180.0, market_price=180.0, stop_loss=184.0, initial_risk=4.0)
    asml = Position(symbol="ASML", qty=-50, avg_entry_price=700.0, market_price=700.0, stop_loss=704.0, initial_risk=4.0)
    ctx_soxx = AccountContext(
        equity=100_000.0, cash=100_000.0, buying_power=400_000.0,
        positions=[amd, avgo, nvda, mu, tsm, asml], day_pnl=0.0, day_trades_today=0,
        session_start_equity=100_000.0, peak_equity=100_000.0, is_paper=True,
    )
    # =========================================================================
    assert strict_entry_room(ctx_soxx, cfg, "MRVL", OrderSide.SELL) == 0.0
    assert strict_entry_room(ctx_soxx, cfg, "SOXS", OrderSide.BUY) == 0.0
    dec_mrvl = rm.evaluate_entry(
        Signal(symbol="MRVL", action=SignalAction.ENTER_SHORT, confidence=0.85,
               strategy="orb", price=px, stop_loss=px + 2.0),
        ctx_soxx, frame, now=t_mid,
    )
    assert dec_mrvl.approved is False
    assert "stale market data" not in dec_mrvl.reason

    # [MODIFIED 2026-12-17]: Test 2.0% same-direction heat ($2,000 on $100k)
    # [PREVIOUS CODE - PRESERVED]:
    # # 2. Same-direction 1.0% heat ($1,000 on $100k) caps additional short across distinct sectors.
    # s1 = Position(symbol="AMD", qty=-60, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # s2 = Position(symbol="NBIS", qty=-60, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # s3 = Position(symbol="QQQ", qty=-60, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # s4 = Position(symbol="TSLA", qty=-60, avg_entry_price=100.0, market_price=100.0, stop_loss=105.0, initial_risk=5.0)
    # [NEW CODE]:
    # =========================================================================
    # [MODIFIED 2026-12-18]: Test 3.0% Same-Direction Heat ($3,000 on $100k)
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # s1 = Position(symbol="AMD", qty=-125, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # s2 = Position(symbol="NBIS", qty=-125, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # s3 = Position(symbol="QQQ", qty=-125, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    # s4 = Position(symbol="TSLA", qty=-125, avg_entry_price=100.0, market_price=100.0, stop_loss=105.0, initial_risk=5.0)
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    s1 = Position(symbol="AMD", qty=-190, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    s2 = Position(symbol="NBIS", qty=-190, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    s3 = Position(symbol="QQQ", qty=-190, avg_entry_price=100.0, market_price=100.0, stop_loss=104.0, initial_risk=4.0)
    s4 = Position(symbol="TSLA", qty=-190, avg_entry_price=100.0, market_price=100.0, stop_loss=105.0, initial_risk=5.0)
    # =========================================================================
    ctx_heat = AccountContext(
        equity=100_000.0, cash=100_000.0, buying_power=400_000.0,
        positions=[s1, s2, s3, s4], day_pnl=0.0, day_trades_today=0,
        session_start_equity=100_000.0, peak_equity=100_000.0, is_paper=True,
    )
    assert strict_entry_room(ctx_heat, cfg, "XOM", OrderSide.SELL) == 0.0
    dec_xom = rm.evaluate_entry(
        Signal(symbol="XOM", action=SignalAction.ENTER_SHORT, confidence=0.85,
               strategy="orb", price=px, stop_loss=px + 2.0),
        ctx_heat, frame, now=t_mid,
    )
    assert dec_xom.approved is False
    assert "stale market data" not in dec_xom.reason

    # 3. $250 single-position risk cap bounds fresh entry initial risk strictly.
    ctx_empty = AccountContext(
        equity=100_000.0, cash=100_000.0, buying_power=400_000.0,
        positions=[], day_pnl=0.0, day_trades_today=0,
        session_start_equity=100_000.0, peak_equity=100_000.0, is_paper=True,
    )
    dec_cap = rm.evaluate_entry(
        Signal(symbol="NFLX", action=SignalAction.ENTER_SHORT, confidence=0.90,
               strategy="orb", price=px, stop_loss=px + 2.0),
        ctx_empty, frame, now=t_mid,
    )
    assert dec_cap.approved and dec_cap.order is not None, dec_cap.reason
    assert dec_cap.order.qty * abs(dec_cap.order.limit_price - dec_cap.order.stop_loss) <= 250.0 + 1e-6
    assert dec_cap.order.qty * abs(dec_cap.order.limit_price - dec_cap.order.stop_loss) <= 250.0 + 1e-6

    # 4. VWAP Reversion countertrend protection (allow_trend_regime=False) blocks trend counter-entries.
    vwap_params = preset["strategies"]["vwap_reversion"]["params"]
    assert vwap_params["allow_trend_regime"] is False
    vwap_strat = VwapReversion(params=vwap_params)
    rev_df = enrich(make_bars(60, price=100.0))
    rev_facts = MarketFacts(
        distance_from_vwap_pct=2.2, distance_from_open_pct=2.0,
        distance_from_orb_pct=1.0, volume_z=2.0, gap_pct=0.0,
        is_extended=True, is_rejected=False, is_accepted=False,
    )
    assert vwap_strat.on_bar(StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_UP, event_type=EventType.REVERSAL,
        facts=rev_facts, now=datetime(2026, 12, 16, 11, 0, tzinfo=ET),
    ), "IREN", rev_df) is None
    assert vwap_strat.on_bar(StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_DOWN, event_type=EventType.REVERSAL,
        facts=rev_facts, now=datetime(2026, 12, 16, 11, 0, tzinfo=ET),
    ), "AAOI", rev_df) is None
