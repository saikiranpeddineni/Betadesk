"""Regression tests for the core wiring fix pass (engine/scanner/clock/
premarket/settings_sync/logging/domain/participation)."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from datetime import UTC, date, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.core.clock import MarketClock, nyse_early_close, nyse_holidays
from app.core.domain import (
    InsightItem,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Signal,
    SignalAction,
    TradeRecord,
)
from app.core.engine import TradingEngine, _env_float
from app.core.logging import AppLog
from app.core.participation import ParticipationTracker, ShadowBook, geometry_ok
from app.core.premarket import PremarketEngine, _prior_session_close
from app.core.scanner import (
    _DISCOVERY_MIN_PREV_CLOSE,
    _DISCOVERY_STALE_SEC,
    is_clean_equity_symbol,
)
from app.core.settings_sync import (
    export_active_preset,
    import_active_preset,
    preset_hash,
    seed_or_sync_settings,
)


def _engine() -> TradingEngine:
    eng = object.__new__(TradingEngine)
    eng.mode = "paper"
    eng.silent = False
    eng.publish = MagicMock()
    eng.recent_orders = deque(maxlen=200)
    eng._bg_tasks = set()
    eng._sec_warmup_inflight = set()
    eng._publish_positions_task = None
    eng._active_stops = {}
    eng._floor_requested = {}
    eng.db = MagicMock()
    return eng


# --- scanner ---------------------------------------------------------------

def test_discovery_constants_defined():
    assert _DISCOVERY_STALE_SEC > 0
    assert _DISCOVERY_MIN_PREV_CLOSE >= 5.0


@pytest.mark.parametrize("sym", ["SNOW", "PLTR", "W", "U", "R", "AAPL", "GOOGL", "BRK.B", "BRK.A"])
def test_clean_symbol_accepts_operating_companies(sym):
    assert is_clean_equity_symbol(sym)


@pytest.mark.parametrize("sym", ["ABCDW", "ABCDU", "ABCDR", "ABCWS", "ABC.W", "XYZ.U",
                                 "PREF$A", "BRK.C", "TESTWS", ""])
def test_clean_symbol_rejects_warrants_units_rights(sym):
    assert not is_clean_equity_symbol(sym)


def test_env_float_defensive(monkeypatch):
    monkeypatch.setenv("BOT_X_TEST", "not-a-number")
    assert _env_float("BOT_X_TEST", 1.5) == 1.5
    monkeypatch.setenv("BOT_X_TEST", "nan")
    assert _env_float("BOT_X_TEST", 1.5) == 1.5
    monkeypatch.setenv("BOT_X_TEST", "2.5")
    assert _env_float("BOT_X_TEST", 1.5) == 2.5


# --- clock -----------------------------------------------------------------

def test_nyse_holidays_computed():
    h2026 = nyse_holidays(2026)
    assert date(2026, 1, 19) in h2026    # MLK
    assert date(2026, 2, 16) in h2026    # Presidents
    assert date(2026, 4, 3) in h2026     # Good Friday
    assert date(2026, 5, 25) in h2026    # Memorial
    assert date(2026, 7, 3) in h2026     # Jul 4 Sat -> observed Fri
    assert date(2026, 9, 7) in h2026     # Labor
    assert date(2026, 11, 26) in h2026   # Thanksgiving
    assert date(2027, 12, 24) in nyse_holidays(2027)  # Christmas Sat -> Fri
    assert date(2027, 12, 31) in nyse_holidays(2027)  # New Year Sat -> Fri prior


def test_nyse_early_closes():
    assert nyse_early_close(date(2026, 11, 27))       # day after Thanksgiving
    assert nyse_early_close(date(2026, 12, 24))
    assert not nyse_early_close(date(2026, 7, 3))     # full holiday in 2026
    assert nyse_early_close(date(2025, 7, 3))
    clock = MarketClock()
    # 13:30 ET on early-close day is closed; minutes_to_close uses 13:00.
    dt = datetime(2026, 11, 27, 18, 30, tzinfo=UTC)   # 13:30 EST
    assert not clock.is_open(dt)
    assert clock.session_close(dt).time() == time(13, 0)
    assert not clock.is_trading_day(date(2026, 4, 3))


# --- logging / domain ------------------------------------------------------

def test_recent_limit_zero_returns_none():
    log = AppLog()
    log.info("t", "one")
    log.info("t", "two")
    assert log.recent(0) == []
    assert log.recent(-1) == []
    assert len(log.recent(1)) == 1


def test_trade_record_additive_fields_and_insight_shape():
    tr = TradeRecord(symbol="AAPL", side="long", qty=1, entry_price=100,
                     exit_price=101, entry_at=datetime.now(UTC),
                     exit_at=datetime.now(UTC), pnl=1, pnl_pct=1)
    assert tr.vol_z is None and tr.ext_vwap_atr is None and tr.features == {}
    item = InsightItem(kind="signal", title="t", detail="d", symbol="AAPL")
    payload = item.model_dump(mode="json")
    assert payload["kind"] == "signal" and payload["title"] == "t" and "id" in payload


# --- participation ---------------------------------------------------------

def test_geometry_wrong_side_rejected():
    assert geometry_ok("orb", 100, 98, 104)[0]          # long ok
    assert geometry_ok("orb", 100, 102, 96)[0]          # short ok
    assert not geometry_ok("orb", 100, 102, 104)[0]     # stop wrong side
    assert not geometry_ok("orb", 100, 98, 96)[0]       # target wrong side
    assert geometry_ok("orb", 100, 98, None)[0]         # runner: no target


def _sig(action, **kw):
    return Signal(symbol="AAPL", action=action, confidence=0.5, strategy="orb",
                  price=100.0, stop_loss=98.0, take_profit=104.0, **kw)


def test_shadow_book_exit_is_not_a_short():
    book = ShadowBook()
    book.record(_sig(SignalAction.EXIT), "momentum", "lost conflict")
    book.record(_sig(SignalAction.SCALE_OUT_HALF), "momentum", "lost conflict")
    assert book.open == []
    book.record(Signal(symbol="AAPL", action=SignalAction.ENTER_SHORT, confidence=0.5, strategy="orb", price=100.0, stop_loss=102.0, take_profit=96.0), "momentum", "lost conflict")
    assert len(book.open) == 1 and book.open[0].is_long is False


def test_shadow_expire_clears_last_prices_and_load_validation():
    book = ShadowBook()
    book.record(_sig(SignalAction.ENTER_LONG), "momentum", "x")
    book.update("AAPL", 101.0)
    book.expire_eod()
    assert book.open == [] and book.last_prices == {}
    book2 = ShadowBook()
    book2.load_state({"open": [
        {"strategy": "orb", "symbol": "AAPL", "is_long": True, "entry": "bad",
         "stop": 98, "target": 104, "winner": "m", "score": None, "reason": ""},
        {"strategy": "orb", "symbol": "MSFT", "is_long": True, "entry": 100,
         "stop": 102, "target": 104, "winner": "m", "score": None, "reason": ""},
        "garbage",
    ], "resolved": [{"strategy": "orb", "shadow_r": 1.0}, 42],
        "last_prices": {"AAPL": "x", "MSFT": 10}})
    assert book2.open == []                     # bad + wrong-side dropped
    assert len(book2.resolved) == 1
    assert book2.last_prices == {"MSFT": 10.0}


def test_participation_load_state_corrupt():
    tracker = ParticipationTracker()
    tracker.load_state({"sessions": "notalist", "today": 5,
                        "signals_today": {"ORB": "x"},
                        "counters": {"orb": {"signals": "3", "pnl": "nan-ish"},
                                     "bad": 42}})
    assert tracker.sessions == []
    assert tracker.counters["orb"].signals == 3
    assert tracker.counters["orb"].pnl == 0.0


# --- premarket -------------------------------------------------------------

def _pm_frame(prev_close: float, pm_price: float) -> pd.DataFrame:
    idx = pd.DatetimeIndex([
        datetime(2026, 1, 5, 21, 0, tzinfo=UTC),    # prior session close bar
        datetime(2026, 1, 6, 13, 0, tzinfo=UTC),    # 08:00 ET premarket
        datetime(2026, 1, 6, 14, 0, tzinfo=UTC),    # 09:00 ET premarket
    ])
    closes = [prev_close, pm_price, pm_price]
    return pd.DataFrame({
        "open": closes, "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes], "close": closes,
        "volume": [1000, 30000, 30000],
    }, index=idx)


def test_prior_session_close():
    df = _pm_frame(100.0, 110.0)
    assert _prior_session_close(df, date(2026, 1, 6)) == 100.0
    assert _prior_session_close(df.iloc[1:], date(2026, 1, 6)) is None


@pytest.mark.asyncio
async def test_premarket_negative_gap_geometry_mirrored(monkeypatch):
    async def _no_filings(sym):
        return {}
    monkeypatch.setattr("app.core.premarket.SecEdgarShield.get_recent_filings",
                        staticmethod(_no_filings))
    engine = PremarketEngine(data_manager=None, risk_config=None)
    as_of = datetime(2026, 1, 6, 14, 15, tzinfo=UTC)
    result = await engine.analyze_candidates(
        ["AAPL"], as_of=as_of, bars_dict={"AAPL": _pm_frame(100.0, 90.0),
                                         "SPY": _pm_frame(100.0, 99.0)})
    plans = result.focus_tier_1 + result.secondary_tier_2
    assert plans and plans[0].gap_pct == pytest.approx(-10.0)
    plan = plans[0]
    # Short geometry: target < entry < stop.
    assert plan.planned_target < plan.planned_entry < plan.planned_stop


@pytest.mark.asyncio
async def test_premarket_dataframe_or_no_crash(monkeypatch):
    async def _no_filings(sym):
        return {}
    monkeypatch.setattr("app.core.premarket.SecEdgarShield.get_recent_filings",
                        staticmethod(_no_filings))
    engine = PremarketEngine(data_manager=None, risk_config=None)
    # Non-empty DataFrame in bars_dict used to crash on truthiness.
    result = await engine.analyze_candidates(
        ["AAPL"], as_of=datetime(2026, 1, 6, 14, 15, tzinfo=UTC),
        bars_dict={"AAPL": _pm_frame(100.0, 105.0)})
    plans = result.focus_tier_1 + result.secondary_tier_2
    assert plans and plans[0].gap_pct == pytest.approx(5.0)
    assert plans[0].planned_stop < plans[0].planned_entry < plans[0].planned_target


# --- settings_sync ---------------------------------------------------------

class _FakeDB:
    def __init__(self, settings=None):
        self.settings = settings or {}

    def get_setting(self, key, mode=None):
        return self.settings.get((mode, key))

    def set_setting(self, key, value, mode=None):
        self.settings[(mode, key)] = value


def test_preset_hash_canonical_sparse_vs_expanded_and_has_key():
    from app.config import RiskConfig
    sparse = {"mode": "paper", "risk_config": {"min_price": 5.0},
              "strategies": {}, "pinned_symbols": ["aapl", "MSFT", "AAPL"],
              "gemini_settings": {"model": "m", "has_key": True}}
    expanded = {"mode": "paper",
                "risk_config": RiskConfig(min_price=5.0).model_dump(mode="json"),
                "strategies": {}, "pinned_symbols": ["MSFT", "AAPL"],
                "gemini_settings": {"model": "m", "has_key": False}}
    assert preset_hash(sparse) == preset_hash(expanded)


def test_import_writes_empty_values(tmp_path):
    path = tmp_path / "preset.json"
    payload = {"mode": "paper", "risk_config": {"min_price": 5.0},
               "strategies": {}, "pinned_symbols": [], "gemini_settings": {}}
    payload["content_hash"] = preset_hash(payload)
    path.write_text(json.dumps(payload))
    db = _FakeDB({("paper", "pinned_symbols"): ["AAPL"],
                  ("paper", "strategies"): {"orb": {"enabled": True}}})
    assert import_active_preset(db, "paper", path) is not None
    assert db.get_setting("pinned_symbols", mode="paper") == []
    assert db.get_setting("strategies", mode="paper") == {}


def test_export_invalid_is_explicit_failure(tmp_path):
    db = _FakeDB({("paper", "risk_config"): {"risk_per_trade_pct": 500.0}})
    out = export_active_preset(db, "paper", tmp_path / "preset.json")
    assert out.get("exported") is False and out.get("errors")
    assert not (tmp_path / "preset.json").exists()


def test_seed_validates_before_writes(tmp_path, monkeypatch):
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({
        "mode": "paper", "risk_config": {"risk_per_trade_pct": 500.0},
        "strategies": {"orb": {"enabled": True}}, "pinned_symbols": ["AAPL"]}))
    monkeypatch.setenv("ALPHADESK_PRESET_PATH", str(path))
    db = _FakeDB({("paper", "risk_config"): {"min_price": 5.0}})
    seed_or_sync_settings(db, "paper")
    assert db.get_setting("strategies", mode="paper") is None
    assert db.get_setting("pinned_symbols", mode="paper") is None


# --- engine: reduction / counters / enrich / PDT ---------------------------

@pytest.mark.asyncio
async def test_submit_reduction_resizes_back_on_rejection():
    eng = _engine()
    eng.broker = SimpleNamespace(
        submit=AsyncMock(return_value=Order(
            symbol="AAPL", side=OrderSide.SELL, qty=5,
            order_type=OrderType.MARKET, status=OrderStatus.REJECTED)),
        resize_protective_orders=AsyncMock(return_value=True))
    req = OrderRequest(symbol="AAPL", side=OrderSide.SELL, qty=5)
    assert await eng._submit_reduction(req, full_qty=10) is None
    eng.broker.resize_protective_orders.assert_awaited_once_with("AAPL", 10)


@pytest.mark.asyncio
async def test_submit_reduction_resizes_back_on_exception():
    eng = _engine()
    eng.broker = SimpleNamespace(
        submit=AsyncMock(side_effect=RuntimeError("boom")),
        resize_protective_orders=AsyncMock(return_value=True))
    req = OrderRequest(symbol="AAPL", side=OrderSide.SELL, qty=5)
    assert await eng._submit_reduction(req, full_qty=10) is None
    eng.broker.resize_protective_orders.assert_awaited_once_with("AAPL", 10)


def test_enrich_positions_read_only_no_fabrication():
    eng = _engine()
    lot = SimpleNamespace(strategy="orb", stop_loss=None, entry_ts=None)
    eng.portfolio = SimpleNamespace(_lots={"AAPL": lot})
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100.0, market_price=101.0)
    out = eng.enrich_positions([pos])
    assert out[0]["stop_loss"] is None and out[0]["take_profit"] is None
    assert eng._active_stops == {} and lot.stop_loss is None


def test_enrich_positions_rejects_wrong_side_recent_stop():
    eng = _engine()
    eng.portfolio = SimpleNamespace(_lots={})
    eng.recent_orders.appendleft(Order(
        symbol="AAPL", side=OrderSide.BUY, qty=10, order_type=OrderType.MARKET,
        stop_loss=105.0, leg="entry"))  # above market for a long: stale
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100.0, market_price=101.0)
    assert eng.enrich_positions([pos])[0]["stop_loss"] is None


def test_rolling_day_trades_et_dates_no_dedupe():
    eng = _engine()
    eng.clock = MarketClock()
    # Two round trips same symbol/day + one exiting 20:00 ET (next UTC day).
    def tr(entry, exit_):
        return TradeRecord(symbol="AAPL", side="long", qty=1, entry_price=100,
                           exit_price=101, entry_at=entry, exit_at=exit_,
                           pnl=1, pnl_pct=1)
    eng.portfolio = SimpleNamespace(trades=[
        tr(datetime(2026, 1, 6, 15, 0, tzinfo=UTC), datetime(2026, 1, 6, 16, 0, tzinfo=UTC)),
        tr(datetime(2026, 1, 6, 17, 0, tzinfo=UTC), datetime(2026, 1, 6, 18, 0, tzinfo=UTC)),
        tr(datetime(2026, 1, 6, 19, 0, tzinfo=UTC), datetime(2026, 1, 7, 1, 0, tzinfo=UTC)),
        tr(datetime(2025, 12, 20, 15, 0, tzinfo=UTC), datetime(2025, 12, 20, 16, 0, tzinfo=UTC)),
    ])
    assert eng._rolling_day_trades(datetime(2026, 1, 6, 21, 0, tzinfo=UTC)) == 3


@pytest.mark.asyncio
async def test_purge_unpinned_aborts_on_broker_failure():
    eng = _engine()
    eng.watchlist = ["AAPL", "MSFT"]
    eng.pinned_symbols = {"AAPL"}
    eng._session_movers = set()
    eng.broker = SimpleNamespace(positions=AsyncMock(side_effect=RuntimeError("down")))
    assert await eng.purge_unpinned() == []
    assert eng.watchlist == ["AAPL", "MSFT"]


@pytest.mark.asyncio
async def test_toggle_pin_preserves_base_watchlist(monkeypatch):
    eng = _engine()
    eng.watchlist = ["AAPL", "MSFT", "NVDA"]
    eng.pinned_symbols = {"AAPL"}
    eng._base_watchlist = ["AAPL", "NVDA"]   # NVDA user-added, unpinned
    eng.scanner = None
    eng.data = None
    eng.status = lambda: {}
    monkeypatch.setattr("app.core.settings_sync.export_active_preset",
                        lambda *a, **k: {})
    await eng.toggle_pin("MSFT", True)
    assert "NVDA" in eng._base_watchlist and "MSFT" in eng._base_watchlist
    await eng.toggle_pin("MSFT", False)
    assert "NVDA" in eng._base_watchlist


@pytest.mark.asyncio
async def test_background_tasks_supervised_and_cancelled():
    eng = _engine()
    started = asyncio.Event()

    async def _long():
        started.set()
        await asyncio.sleep(60)

    async def _boom():
        raise RuntimeError("bg fail")

    eng._spawn(_long(), name="long")
    eng._spawn(_boom(), name="boom")
    await started.wait()
    await asyncio.sleep(0.05)
    await eng._cancel_background()
    assert all(t.done() for t in eng._bg_tasks)


def test_sec_warmup_suppressed_when_silent_and_deduped():
    eng = _engine()
    eng.silent = True
    eng._spawn_sec_warmup(["AAPL"])
    assert eng._sec_warmup_inflight == set()


@pytest.mark.asyncio
async def test_gemini_timed_sets_circuit_cooldown():
    eng = _engine()
    eng.gemini_council = SimpleNamespace(model="m1", _model_cooldown={})
    eng._gemini_budget_sec = 0.05

    async def _slow():
        await asyncio.sleep(5)

    assert await eng._gemini_timed(_slow(), label="harvest") is None
    assert eng.gemini_council._model_cooldown.get("m1", 0) > 0


def test_shadow_book_persist_always_writes_empty():
    eng = _engine()
    eng._banked_1r = set()
    eng._scaled_out_symbols = set()
    eng._exhaustion_harvested = set()
    eng._decay_harvested = set()
    eng._scale_out_targets = {}
    eng._scale_out_fired = set()
    eng._bank_target_r = {}
    eng._runner_extended_symbols = set()
    eng._last_harvest_eval_r = {}
    eng._trail_water = {}
    eng._peak_r = {}
    eng._session_ticker_losses = {}
    eng.clock = MarketClock()
    eng.portfolio = SimpleNamespace(_lots={})
    eng.broker = None
    eng.risk = None
    eng.pipeline = SimpleNamespace(
        shadow_book=SimpleNamespace(to_state=lambda: {"open": []}))
    eng._persist_runtime_state()
    calls = [c for c in eng.db.set_setting.call_args_list
             if c.args and c.args[0] == "shadow_book"]
    assert calls and calls[0].args[1] == {"open": []}
