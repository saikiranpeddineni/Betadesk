"""Wiring audit regressions: brokers / data / db (fix pass, no halts)."""
from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.brokers import alpaca as alpaca_mod
from app.brokers.alpaca import AlpacaBroker
from app.brokers.base import StopUpdateResult, StopUpdateStatus, classify_rejection, make_broker
from app.brokers.paper import PaperBroker
from app.core.domain import Order, OrderRequest, OrderSide, OrderStatus, OrderType, Position
from app.data import sec_edgar
from app.data.alpaca_data import AlpacaDataProvider
from app.data.base import DataProvider, empty_bars
from app.data.manager import DataManager
from app.data.store import BarCache
from app.data.synthetic import SyntheticProvider
from app.db.database import Database, OrderRow, SettingRow

NOW = datetime(2026, 1, 6, 15, 30, tzinfo=UTC)  # Tue 10:30 ET


def run(coro):
    return asyncio.run(coro)


# ---------- base ----------
def test_classify_and_hedged_unknown_compat():
    assert classify_rejection("insufficient qty available") == "insufficient_qty"
    assert classify_rejection("insufficient buying power") == "insufficient_buying_power"
    r = StopUpdateResult(False, StopUpdateStatus.FAILED, "AAPL", 99, hedged_unknown=True)
    assert r.hedged_unknown and r.hedged is True and r.retryable  # legacy: no emergency exit
    r2 = StopUpdateResult(False, StopUpdateStatus.FAILED, "AAPL", 99, hedged=False)
    assert not r2.hedged_unknown and r2.hedged is False


def test_cancel_all_continues_on_failure():
    b = PaperBroker()
    b._orders = {i: Order(id=i, symbol="A", side=OrderSide.BUY, qty=1,
                          order_type=OrderType.LIMIT, limit_price=1) for i in "abc"}
    b._resting = list("abc")
    orig = b.cancel

    async def flaky(oid):
        if oid == "b":
            raise RuntimeError("boom")
        return await orig(oid)
    b.cancel = flaky
    assert run(b.cancel_all()) == 2


# ---------- paper ----------
def test_paper_persistence_restore_mode_scoped(tmp_path):
    db = Database(tmp_path / "t.db")
    b = PaperBroker(starting_cash=100_000, slippage_bps=0, db=db, mode="demo")
    run(b.connect())
    b.update_price("AAPL", 100.0, NOW)
    run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10,
                              order_type=OrderType.MARKET, stop_loss=95, strategy="orb")))
    b.update_price("MSFT", 50.0, NOW)
    run(b.submit(OrderRequest(symbol="MSFT", side=OrderSide.BUY, qty=5,
                              order_type=OrderType.LIMIT, limit_price=40)))
    b2 = PaperBroker(starting_cash=100_000, slippage_bps=0, db=db, mode="demo")
    run(b2.connect())
    assert b2.cash == pytest.approx(99_000)
    pos = run(b2.positions())
    assert len(pos) == 1 and pos[0].symbol == "AAPL" and pos[0].stop_loss == 95
    assert [o.symbol for o in run(b2.open_orders())] == ["MSFT"]
    b3 = PaperBroker(db=db, mode="paper")  # other mode: no bleed
    run(b3.connect())
    assert run(b3.positions()) == [] and b3.cash == 100_000


def test_paper_margin_gate_and_make_broker_config():
    settings = SimpleNamespace(paper_starting_cash=100_000, paper_slippage_bps=0,
                               paper_commission_per_share=0, paper_allow_margin=False,
                               mode="demo")
    b = make_broker("paper_sim", settings)
    assert b.allow_margin is False
    b.update_price("XYZ", 100.0, NOW)
    # Short 2000 sh = $200k = 2x equity: rejected without margin, allowed with.
    o = run(b.submit(OrderRequest(symbol="XYZ", side=OrderSide.SELL, qty=2000,
                                  order_type=OrderType.MARKET, stop_loss=110)))
    assert o.status == OrderStatus.REJECTED
    b2 = PaperBroker(starting_cash=100_000, slippage_bps=0, allow_margin=True)
    b2.update_price("XYZ", 100.0, NOW)
    o2 = run(b2.submit(OrderRequest(symbol="XYZ", side=OrderSide.SELL, qty=2000,
                                    order_type=OrderType.MARKET, stop_loss=110)))
    assert o2.status == OrderStatus.FILLED
    assert run(b2.account()).buying_power == pytest.approx(400_000)


def test_paper_stop_validate_market_default_and_leg():
    b = PaperBroker(starting_cash=100_000, slippage_bps=0)
    b.update_price("AAPL", 100.0, NOW)
    run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10, stop_loss=95)))
    res = run(b.update_stop_loss("AAPL", 101))  # through market: rejected by default
    assert not res.ok and res.status == StopUpdateStatus.REJECTED_GEOMETRY and res.hedged
    assert run(b.update_stop_loss("AAPL", 99)).ok
    exit_o = run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.SELL, qty=5)))
    assert exit_o.leg == "exit"  # position-reducing inference
    pos = run(b.positions())[0]
    assert pos.partial_exit_hit is True and pos.qty == 5


def test_paper_resting_bp_recheck_day_expiry_ioc():
    b = PaperBroker(starting_cash=1_000, slippage_bps=0, allow_margin=False)
    b.update_price("AAPL", 100.0, NOW)
    run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=5,
                              order_type=OrderType.LIMIT, limit_price=90)))  # resting
    # Spend most cash elsewhere, then price falls through limit: BP recheck rejects.
    b.update_price("MSFT", 100.0, NOW)
    run(b.submit(OrderRequest(symbol="MSFT", side=OrderSide.BUY, qty=9,
                              order_type=OrderType.MARKET)))
    b.update_price("AAPL", 89.0, NOW + timedelta(minutes=1))
    orders = list(b._orders.values())
    assert any(o.symbol == "AAPL" and o.status == OrderStatus.REJECTED for o in orders)
    assert [p.symbol for p in run(b.positions())] == ["MSFT"]
    # IOC non-marketable expires; DAY resting expires next session.
    b2 = PaperBroker(starting_cash=100_000, slippage_bps=0)
    b2.update_price("AAPL", 100.0, NOW)
    ioc = run(b2.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=1,
                                     order_type=OrderType.LIMIT, limit_price=90,
                                     time_in_force="ioc")))
    assert ioc.status == OrderStatus.CANCELED and run(b2.open_orders()) == []
    day = run(b2.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=1,
                                     order_type=OrderType.LIMIT, limit_price=90)))
    assert run(b2.open_orders())
    b2.update_price("AAPL", 95.0, NOW + timedelta(days=1))  # next session
    assert run(b2.open_orders()) == [] and day.status == OrderStatus.CANCELED


def test_paper_lot_add_flip_and_stale_close():
    b = PaperBroker(starting_cash=100_000, slippage_bps=0)
    b.update_price("AAPL", 100.0, NOW)
    run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10, stop_loss=95)))
    run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10, stop_loss=96)))
    pos = run(b.positions())[0]
    assert pos.initial_qty == 20 and pos.initial_risk is not None
    run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.SELL, qty=30, stop_loss=110)))
    pos = run(b.positions())[0]
    assert pos.qty == -10 and pos.initial_qty == -10 and pos.trail_high == 100
    assert pos.initial_risk == pytest.approx(10) and pos.partial_exit_hit is False
    b._last_price.clear(); b._price_ts.clear()
    closed = run(b.close_position("AAPL", reason="manual"))
    assert closed.leg == "exit" and "stale_price_guard" in closed.reason


# ---------- alpaca ----------
def _broker() -> AlpacaBroker:
    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._ensure_state()
    return broker


def _raw(oid="o1", symbol="AAPL", side="buy", qty="10", typ="limit", legs=None, **kw):
    d = dict(id=oid, client_order_id="cid1", symbol=symbol, side=side, qty=qty, type=typ,
             limit_price="100", stop_price=None, status="new", filled_qty="0",
             filled_avg_price=None, submitted_at=NOW, filled_at=None, legs=legs or [])
    d.update(kw)
    return SimpleNamespace(**d)


def test_nested_stop_is_delivered_once_and_recovered_in_session_history():
    broker = _broker()
    child = _raw("stop", side="sell", typ="stop", status="filled", filled_qty="10",
                 filled_avg_price="95", filled_at=NOW + timedelta(minutes=4))
    parent = _raw("entry", status="filled", filled_qty="10", filled_avg_price="100",
                  filled_at=NOW, legs=[child])
    broker._client.get_orders.return_value = [parent]
    run(broker.poll_fills())
    entry, stop = broker.drain_fills()
    assert (entry.order_id, stop.order_id, stop.order_snapshot.parent_id) == ("entry", "stop", "entry")
    broker._client.get_orders.return_value = [parent, child]
    run(broker.poll_fills())
    assert broker.drain_fills() == []
    history = run(broker.get_session_closed_orders(NOW.date()))
    assert [order.id for order in history] == ["entry", "stop"]


def test_alpaca_leg_threading_and_working_entries():
    b = _broker()
    b._client.get_account = MagicMock(return_value=SimpleNamespace(buying_power="1000000"))
    b._client.submit_order = MagicMock(return_value=_raw("entry1"))
    o = run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10,
                                  order_type=OrderType.LIMIT, limit_price=100,
                                  stop_loss=95, strategy="orb")))
    assert o.leg == "entry" and "entry1" in b._working_entry_ids
    # Exit inferred from known position; not a working entry.
    b._known_positions["AAPL"] = 10
    b._client.submit_order = MagicMock(return_value=_raw("exit1", side="sell"))
    o2 = run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.SELL, qty=5,
                                   order_type=OrderType.LIMIT, limit_price=101,
                                   reason="scale_out")))
    assert o2.leg == "scale_out" and "exit1" not in b._working_entry_ids
    o3 = run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.SELL, qty=5,
                                   order_type=OrderType.LIMIT, limit_price=101), leg="exit"))
    assert o3.leg == "exit"


def test_alpaca_qty_inf_cid_no_mutation_uniqueness():
    b = _broker()
    req = OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10,
                       order_type=OrderType.LIMIT, limit_price=100, strategy="orb")
    req.qty = math.inf  # bypass pydantic gt check like a corrupted caller
    assert run(b.submit(req)).status == OrderStatus.REJECTED
    b._client.get_account = MagicMock(return_value=SimpleNamespace(buying_power="1000000"))
    b._client.submit_order = MagicMock(return_value=_raw("x1"))
    long_cid = "a" * 60
    r1 = OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=1, order_type=OrderType.LIMIT,
                      limit_price=100, stop_loss=95, strategy="orb", client_order_id=long_cid)
    r2 = r1.model_copy(update={"client_order_id": "a" * 59 + "b"})
    o1, o2 = run(b.submit(r1)), run(b.submit(r2))
    assert r1.client_order_id == long_cid  # caller not mutated
    assert len(o1.client_order_id) <= 48 and o1.client_order_id != o2.client_order_id


def test_alpaca_positions_no_fabricated_target_reducing_only():
    b = _broker()
    b._position_meta["AAPL"] = {"opened_at": NOW, "initial_qty": 10.0, "initial_risk": 5.0}
    b._symbol_strategies["AAPL"] = "orb"
    b._client.get_all_positions = MagicMock(return_value=[
        SimpleNamespace(symbol="AAPL", qty="10", side="long",
                        avg_entry_price="100", current_price="101")])
    stop = _raw("s1", side="sell", typ="stop", stop_price="95", limit_price=None)
    add_limit = _raw("a1", side="buy", typ="limit", limit_price="90")  # same-side: not target
    b._client.get_orders = MagicMock(return_value=[stop, add_limit])
    pos = run(b.positions())[0]
    assert pos.stop_loss == 95 and pos.take_profit is None  # no fabricated 2R
    assert pos.opened_at == NOW and pos.initial_qty == 10 and pos.strategy == "orb"


def test_alpaca_close_notfound_vs_transient_and_strategy():
    b = _broker()
    b._symbol_strategies["AAPL"] = "orb"
    b._client.get_orders = MagicMock(return_value=[])
    b._client.close_position = MagicMock(return_value=_raw("c1", side="sell", typ="market",
                                                           limit_price=None))
    o = run(b.close_position("AAPL", reason="exit"))
    assert o.leg == "exit" and o.strategy == "orb"
    b._client.close_position = MagicMock(side_effect=Exception("40410000 position does not exist"))
    assert run(b.close_position("AAPL")) is None
    b._client.close_position = MagicMock(side_effect=Exception("503 unavailable"))
    b._client.get_open_position = MagicMock(side_effect=Exception("503 unavailable"))
    with pytest.raises(RuntimeError):
        run(b.close_position("AAPL"))


def test_alpaca_update_stop_unknown_and_resize_no_stop():
    b = _broker()
    b._client.get_open_position = MagicMock(side_effect=Exception("503 unavailable"))
    b._client.get_orders = MagicMock(return_value=[])
    res = run(b.update_stop_loss("AAPL", 95))
    assert not res.ok and res.hedged_unknown and res.retryable
    # Resize: only a same-side limit (entry/add) -> no stop leg -> False.
    b._client.get_open_position = MagicMock(return_value=SimpleNamespace(qty="10", current_price="100"))
    b._client.get_orders = MagicMock(return_value=[_raw("a1", side="buy", typ="limit")])
    assert run(b.resize_protective_orders("AAPL", 5)) is False
    b._client.get_orders = MagicMock(return_value=[
        _raw("t1", side="sell", typ="limit", limit_price="110")])  # target only, no stop
    assert run(b.resize_protective_orders("AAPL", 5)) is False


def test_alpaca_poll_pagination_and_oco_registration():
    b = _broker()
    page1 = [_raw(f"o{i}", submitted_at=NOW + timedelta(seconds=i)) for i in range(500)]
    child = _raw("child1", side="sell", typ="stop", stop_price="95", limit_price=None)
    page2 = [_raw("parent1", submitted_at=NOW + timedelta(seconds=600), legs=[child])]
    b._client.get_orders = MagicMock(side_effect=[page1, page2])
    b._meta["parent1"] = ("orb", "entry")
    run(b.poll_fills())
    assert b._client.get_orders.call_count == 2
    assert b._order_parent_ids["child1"] == "parent1"
    assert b._meta["child1"] == ("orb", "stop_loss") and b._order_leg["child1"] == "stop"
    assert b._poll_cursor is not None


def test_alpaca_extended_market_rejected_open_orders_nested_session_error(monkeypatch):
    b = _broker()

    class FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 1, 6, 12, 0, tzinfo=UTC)  # 07:00 ET extended
            return base.astimezone(tz) if tz else base
    monkeypatch.setattr(alpaca_mod, "datetime", FakeDT)
    o = run(b.submit(OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=1,
                                  order_type=OrderType.MARKET, stop_loss=95)))
    assert o.status == OrderStatus.REJECTED and "extended-hours" in o.reason
    monkeypatch.undo()
    b._client.get_orders = MagicMock(return_value=[])
    run(b.open_orders())
    assert b._client.get_orders.call_args[0][0].nested is True
    b._client.get_orders = MagicMock(side_effect=Exception("down"))
    with pytest.raises(Exception):
        run(b.get_session_closed_orders(NOW.date()))


def test_alpaca_flatten_no_placeholders():
    b = _broker()
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100, market_price=100)
    b.positions = AsyncMock(side_effect=[[pos], []])
    b._client.cancel_orders = MagicMock()
    b._client.close_all_positions = MagicMock()
    assert run(b.flatten_all(reason="eod")) == []


# ---------- data ----------
def test_sip_downgrade_on_get_bars_multi():
    prov = object.__new__(AlpacaDataProvider)
    prov.feed = "sip"; prov._feed_downgraded = False
    calls = []

    def fake_bars(req):
        calls.append(str(req.feed))
        if len(calls) == 1:
            raise Exception("403 subscription required for SIP")
        idx = pd.date_range(NOW, periods=2, freq="1min", tz="UTC")
        df = pd.DataFrame({"open": [1, 1], "high": [1, 1], "low": [1, 1],
                           "close": [1, 1], "volume": [1, 1]}, index=idx)
        df.index = pd.MultiIndex.from_product([["AAPL"], idx], names=["symbol", "timestamp"])
        return SimpleNamespace(df=df)
    prov._client = SimpleNamespace(get_stock_bars=fake_bars)
    out = run(prov.get_bars_multi(["AAPL"], "1Min", start=NOW))
    assert prov.feed == "iex" and len(out["AAPL"]) == 2 and len(calls) == 2


class _FakeProvider(DataProvider):
    name = "alpaca"
    feed = "iex"

    def __init__(self, df):
        self._df = df

    async def get_bars(self, symbol, timeframe="1Min", start=None, end=None, limit=None):
        return self._df

    async def get_quotes(self, symbols):
        return {}


def _bars(start, n):
    idx = pd.date_range(start, periods=n, freq="1min", tz="UTC")
    return pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0,
                         "close": 100.0, "volume": 10.0}, index=idx)


def test_manager_provider_key_history_merge_stale_frame(tmp_path):
    start = datetime(2026, 1, 6, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=60)
    mgr = DataManager(_FakeProvider(_bars(start + timedelta(minutes=30), 30)),
                      tmp_path / "bars.db")
    assert mgr.provider_key == "alpaca:iex"
    mgr.cache.upsert("AAPL", "1Min", _bars(start, 30), provider="alpaca:iex")
    out = run(mgr.history("AAPL", "1Min", start, end))
    assert len(out) == 60  # cached head + fetched tail merged
    assert mgr.is_stale("NOPE") is True
    mgr._frames["AAPL"] = _bars(start, 10)  # completed buckets long ago
    assert len(mgr.frame("AAPL", "5Min")) == 2  # last completed bucket kept


def test_synthetic_resample_limit_cache_quote():
    prov = SyntheticProvider()
    df = run(prov.get_bars("AAPL", "5Min", limit=10))
    assert len(df) == 10
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    a = run(prov.get_bars("AAPL", "1Min", start=start, end=start + timedelta(minutes=30), limit=5))
    b = run(prov.get_bars("AAPL", "1Min", start=start, end=start + timedelta(minutes=30)))
    assert len(a) == 5 and len(b) == 31  # cached range still honors limit
    q = run(prov.get_quotes(["AAPL"]))["AAPL"]
    assert q.bid is not None and q.ask is not None and q.bid < q.price < q.ask


def test_sec_fail_open_short_ttl_and_anchored_path(monkeypatch):
    assert sec_edgar._CIK_CACHE_FILE.replace("\\", "/").endswith("data/sec_cik_map.json")
    assert "/backend/app/data/" not in sec_edgar._CIK_CACHE_FILE.replace("\\", "/") or \
        sec_edgar._CIK_CACHE_FILE.startswith("/")
    calls = {"n": 0}

    async def fake_ensure():
        calls["n"] += 1
    monkeypatch.setattr(sec_edgar.SecEdgarShield, "_ensure_cik_map", classmethod(lambda cls: fake_ensure()))
    monkeypatch.setattr(sec_edgar, "_TICKER_TO_CIK", {})
    sec_edgar._FILING_CACHE.pop("ZZZZ", None)
    r1 = run(sec_edgar.SecEdgarShield.get_recent_filings("ZZZZ"))
    assert r1["fail_open"] is True
    sec_edgar._FILING_CACHE["ZZZZ"]["fetched_at"] = datetime.now(UTC) - timedelta(minutes=6)
    run(sec_edgar.SecEdgarShield.get_recent_filings("ZZZZ"))
    assert calls["n"] == 2  # 5m fail-open TTL expired, refetched
    sec_edgar._FILING_CACHE.pop("ZZZZ", None)


def test_bar_cache_wal_normalize_naive(tmp_path):
    cache = BarCache(tmp_path / "b.db")
    mode = cache._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    df = _bars(datetime(2026, 1, 6, 14, 30), 3)  # naive index
    df.index = df.index.tz_localize(None)
    cache.upsert("AAPL", "1Min", df, provider="alpaca:iex")
    out = cache.query("AAPL", "1Min", datetime(2026, 1, 6, 14, 0),
                      datetime(2026, 1, 6, 15, 0), provider="alpaca:iex")
    assert len(out) == 3 and out.index.tz is not None


# ---------- db ----------
def test_db_order_mode_ts_corrupt_and_settings(tmp_path):
    db = Database(tmp_path / "t.db")
    o = Order(id="o1", symbol="AAPL", side=OrderSide.BUY, qty=1,
              order_type=OrderType.MARKET, submitted_at=NOW)
    db.save_order(o, "demo")
    o2 = o.model_copy(update={"submitted_at": NOW + timedelta(hours=1)})
    db.save_order(o2, "paper")
    assert db.get_order_by_id("o1", "demo") is None
    assert db.get_order_by_id("o1", "paper") is not None
    with db._session() as s:  # corrupt + non-dict payload rows are skipped
        s.add(OrderRow(id="bad", ts=NOW.replace(tzinfo=None), mode="paper", payload="{nope"))
        s.add(OrderRow(id="bad2", ts=NOW.replace(tzinfo=None), mode="paper", payload="[1,2]"))
        s.commit()
    assert [r["id"] for r in db.recent_orders(mode="paper")] == ["o1"]
    db.set_setting("k", {"a": 1})  # legacy
    with db._session() as s:
        s.merge(SettingRow(key="demo:k", value="{corrupt"))
        s.commit()
    assert db.get_setting("k", mode="demo") == {"a": 1}  # corrupt scoped -> legacy
    with pytest.raises(TypeError):
        db.set_setting("when", {"at": NOW})
    with pytest.raises(TypeError):
        db.set_setting("tup", (1, 2))


def test_db_backtests_indexes_equity_ts(tmp_path):
    db = Database(tmp_path / "t.db")
    db.save_backtest("run1", NOW, {"id": "evil", "created_at": "evil", "symbols": "AAPL"},
                     {"params": {"symbols": ["AAPL"]}})
    db.save_backtest("run2", NOW, ["not", "a", "dict"], {"params": {"symbols": ["MSFT"]}})  # type: ignore[arg-type]
    rows = {r["id"]: r for r in db.list_backtests()}
    assert rows["run1"]["created_at"] != "evil" and rows["run1"]["symbols"] == ["AAPL"]
    assert rows["run2"]["symbols"] == ["MSFT"]
    with db.engine.connect() as conn:
        idx = {r[0] for r in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"ix_orders_ts", "ix_trades_symbol", "ix_equity_snapshots_mode"} <= idx
    db.save_equity(100.0, 50.0, "demo", ts=datetime(2026, 1, 6, 15, 30))  # naive = UTC
    hist = db.equity_history("demo")
    assert hist[0][0] == datetime(2026, 1, 6, 15, 30, tzinfo=UTC)
