"""Shared live-path wiring audit regressions (Dec 11/12 evidence).

Covers: Alpaca DERISK exit-reason leak, connect leg seeding, overdue EOD
flatten, participation NaN/geometry/shadow-cost guards, risk setup-factor
strategy awareness + range regime, selection-quality double-count, heat
accounting, pipeline raw-frame/clamps, enrich required columns, Gemini
cascade deadline/semaphore-cancel, tracker validation, scanner sector cap.
"""
from __future__ import annotations

import asyncio
import math
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.brokers.base import Fill
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderSide, Position, Regime, Signal, SignalAction
from app.core.participation import (
    ParticipationTracker, ShadowBook, allocation_multiplier, geometry_ok,
)
from app.indicators.ta import enrich, is_enriched
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars

ET = ZoneInfo("America/New_York")
NOW = MID_SESSION


def _broker():
    b = object.__new__(AlpacaBroker)
    b.is_paper = True
    b._client = MagicMock()
    b._fills = []
    b._emitted_fill_ids = set()
    b._emitted_qty = {}
    b._emitted_notional = {}
    b._meta = {}
    b._working_entry_ids = set()
    b._symbol_meta = {}
    b._trail_meta = {}
    b._order_parent_ids = {}
    b._symbol_strategies = {}
    b._order_leg = {}
    b._known_positions = {}
    return b


def _order(oid="x1", symbol="ASTS", otype="market", **kw):
    o = SimpleNamespace(id=oid, symbol=symbol, type=otype,
                        client_order_id="", legs=None)
    for k, v in kw.items():
        setattr(o, k, v)
    return o


# --- Alpaca exit-reason attribution ---------------------------------------

def test_derisk_entry_reason_never_leaks_into_exit_fill():
    b = _broker()
    b._symbol_meta["ASTS"] = (
        "relative_strength",
        "[DERISK] RELATIVE_LAG vwap-loss | [Gemini unavailable fallback] "
        "Deterministic quant council: quality 7.5/10")
    strat, reason = b._fill_meta(_order())
    assert strat == "relative_strength"
    assert "DERISK" not in reason and "Gemini" not in reason
    assert reason.startswith("alpaca_fill_unattributed")


def test_bracket_child_non_stop_limit_reason_not_entry_reason():
    b = _broker()
    b._meta["parent"] = ("orb", "[DERISK] ORB breakout | Gemini reason")
    b._order_parent_ids["child"] = "parent"
    strat, reason = b._fill_meta(_order(oid="child", otype="market"))
    assert strat == "orb"
    assert reason == "alpaca_bracket_exit:market"


def test_gemini_prefixed_reason_is_entry_leg():
    b = _broker()
    b._meta["o1"] = ("momentum", "[DERISK] target scale stop mentioned")
    o = _order(oid="o1", side="buy", qty=10, limit_price=None,
               status="new", filled_qty=0, filled_avg_price=None,
               submitted_at=NOW, filled_at=None)
    assert b._to_order(o).leg == "entry"


def test_connect_seeds_bracket_legs(monkeypatch):
    b = _broker()
    leg = _order(oid="leg1", otype="stop", filled_qty=50,
                 filled_avg_price=98.0)
    parent = _order(oid="parent", filled_qty=50, filled_avg_price=100.0,
                    legs=[leg])
    b._client.get_account.return_value = SimpleNamespace(equity=100_000.0)

    async def fake_fetch(fn):
        return [parent]
    b._fetch_orders_paginated = fake_fetch
    # alpaca SDK enums imported inside connect(); stub the modules.
    import sys
    import types
    for name in ("alpaca", "alpaca.trading", "alpaca.trading.enums",
                 "alpaca.trading.requests", "alpaca.common",
                 "alpaca.common.enums"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["alpaca.trading.enums"].QueryOrderStatus = SimpleNamespace(ALL="all")
    sys.modules["alpaca.trading.requests"].GetOrdersRequest = object
    sys.modules["alpaca.common.enums"].Sort = SimpleNamespace(ASC="asc")
    asyncio.run(b.connect())
    assert b._emitted_qty["leg1"] == 50
    assert b._order_parent_ids["leg1"] == "parent"


# --- EOD flatten overdue ---------------------------------------------------

def test_flatten_window_stays_due_after_close():
    clock = MarketClock()
    # Friday Dec 11 2026, 16:30 ET: window missed, flatten still due.
    after = datetime(2026, 12, 11, 16, 30, tzinfo=ET)
    assert clock.in_flatten_window(5, after) is True
    before = datetime(2026, 12, 11, 15, 50, tzinfo=ET)
    assert clock.in_flatten_window(5, before) is False
    assert clock.in_flatten_window(0, after) is False
    weekend = datetime(2026, 12, 12, 16, 30, tzinfo=ET)  # Saturday
    assert clock.in_flatten_window(5, weekend) is False


# --- Participation guards --------------------------------------------------

def test_allocation_nan_is_floor_not_cap():
    assert allocation_multiplier(float("nan")) <= 0.45
    assert allocation_multiplier(1.0, float("inf")) <= 0.50


def test_geometry_nan_and_wrong_side_no_target():
    assert geometry_ok("orb", 100.0, float("nan"), None)[0] is False
    assert geometry_ok("orb", float("inf"), 98.0, 104.0)[0] is False
    assert geometry_ok("orb", 100.0, 100.0, None)[0] is False
    assert geometry_ok("orb", 100.0, 98.0, 96.0)[0] is False  # same side
    assert geometry_ok("orb", 100.0, 98.0, None)[0] is True   # runner


def test_shadow_outcome_nan_does_not_poison():
    t = ParticipationTracker()
    t.note_shadow_outcome("trend_pullback", float("nan"))
    t.note_closed("trend_pullback", float("nan"), "junk")
    c = t.counters["trend_pullback"]
    assert c.shadow_n == 0 and c.pnl == 0.0


def _shadow_sig(**kw):
    base = dict(symbol="PL", action=SignalAction.ENTER_LONG, confidence=0.8,
                strategy="trend_pullback", price=100.0, stop_loss=98.0,
                take_profit=104.0)
    base.update(kw)
    return Signal(**base)


def test_shadow_record_rejects_wrong_side_geometry():
    book = ShadowBook()
    book.record(_shadow_sig(stop_loss=102.0), "orb", "conflict", now=NOW)
    assert book.open == []
    book.record(_shadow_sig(price=float("nan")), "orb", "conflict", now=NOW)
    assert book.open == []


def test_shadow_resolution_gap_and_cost_adjusted():
    book = ShadowBook()
    book.record(_shadow_sig(), "orb", "conflict", now=NOW)
    out = book.update("PL", 97.0)  # gap through 98 stop
    # (97-100)/2 = -1.5R minus 10bps cost (0.1/2=0.05R)
    assert out[0]["shadow_r"] == pytest.approx(-1.55)
    assert book.update("PL", float("nan")) == []


def test_shadow_seen_today_survives_restore():
    book = ShadowBook()
    book.record(_shadow_sig(), "orb", "conflict", now=NOW)
    book.update("PL", 104.0)
    restored = ShadowBook()
    restored.load_state(book.to_state())
    restored.record(_shadow_sig(), "orb", "conflict", now=NOW)
    assert restored.open == []  # deduped, not re-shadowed after restart


def test_reserved_probe_slots_case_insensitive():
    t = ParticipationTracker()
    t.note_session("2026-12-11")
    t.note_signal("ORB")
    assert t.reserved_probe_slots("Momentum", ["ORB", "Momentum"]) == 2
    assert t.summary(["ORB"])["strategies"]["orb"]["enabled"] is True


# --- Risk setup factor / selection / heat ----------------------------------

def _rm(**kw):
    return RiskManager(RiskConfig(**kw), MarketClock(always_open=True))


def _ctx(positions=None, **kw):
    base = dict(equity=100_000.0, cash=100_000.0, positions=positions or [],
                day_pnl=0.0, session_start_equity=100_000.0,
                peak_equity=100_000.0, day_trades_today=0, is_paper=True,
                buying_power=100_000.0)
    base.update(kw)
    return AccountContext(**base)


def _sig(**kw):
    base = dict(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8,
                strategy="momentum", price=100.0, stop_loss=98.0,
                take_profit=106.0)
    base.update(kw)
    return Signal(**base)


def _frame(close=100.0, vwap=101.0, vol_z=0.0):
    idx = pd.date_range("2026-01-06 14:30", periods=3, freq="1min", tz="UTC")
    return pd.DataFrame({"open": close, "high": close, "low": close,
                         "close": close, "volume": 50_000.0,
                         "vwap": vwap, "vol_z": vol_z}, index=idx)


def test_setup_factor_vwap_reversion_not_penalized_for_dislocation():
    bars = _frame()  # long below VWAP
    rev = RiskManager._setup_factor(_sig(strategy="vwap_reversion"), bars)
    mom = RiskManager._setup_factor(_sig(strategy="momentum"), bars)
    rs = RiskManager._setup_factor(_sig(strategy="relative_strength"), bars)
    assert rev > mom and rs > mom


def test_setup_factor_raw_frame_vol_neutral():
    raw = _frame().drop(columns=["vol_z", "vwap"])
    assert RiskManager._setup_factor(_sig(), raw) == pytest.approx(
        RiskManager._setup_factor(_sig(), _frame(vwap=0.0, vol_z=0.0)))


def test_setup_factor_range_regime_favors_reversion():
    bars = _frame(vwap=100.0)
    rev = RiskManager._setup_factor(
        _sig(strategy="vwap_reversion", regime=Regime.RANGE), bars)
    mom = RiskManager._setup_factor(
        _sig(strategy="momentum", regime=Regime.RANGE), bars)
    assert rev > mom


def test_selection_bar_not_double_counting_gemini_derisk():
    """Beyond nominal trades, a quality setup derisked 0.30x by Gemini
    must not be selection-banned by an unreachable effective-quality bar."""
    rm = _rm(max_daily_trades=60, max_open_positions=12,
             enable_ai_size_multiplier=True)
    rm.participation.note_session("2026-01-06")
    for name in ("orb", "momentum", "bb_squeeze"):
        for _ in range(25):
            rm.participation.note_submitted(name)
    sig = _sig(confidence=0.95, ml_probability=0.9,
               ai_size_multiplier=0.30, dynamic_size_multiplier=0.30)
    dec = rm.evaluate_entry(sig, _ctx(day_trades_today=75),
                            enrich(make_bars(120, price=100.0, vol=0.0001)),
                            now=NOW)
    assert "selection:" not in (dec.reason or "")


def test_heat_ignores_profit_locked_runner():
    rm = _rm(max_portfolio_heat_pct=0.5, max_same_direction_heat_pct=0.5,
             max_dollar_risk=400.0)
    runner = Position(symbol="MSFT", qty=100, avg_entry_price=100.0,
                      market_price=110.0, stop_loss=105.0, initial_risk=2.0)
    dec = rm.evaluate_entry(_sig(), _ctx([runner]),
                            enrich(make_bars(120, price=100.0, vol=0.0001)),
                            now=NOW)
    assert dec.approved
    # Heat cap is $500; locked runner contributes 0, so qty is risk-sized,
    # not crushed to the 1-share heat remainder.
    assert dec.order.qty > 10


# --- Pipeline / enrich ------------------------------------------------------

def test_pipeline_raw_frame_enriched_and_inputs_clamped():
    from app.strategies.pipeline import SignalPipeline
    model = MagicMock()
    model.score_action.return_value = 0.9
    pipe = SignalPipeline(model, ml_threshold=0.5,
                          expectancy_fn=lambda s, df: 99.0)
    raw = make_bars(120, price=100.0)
    sig = _sig()
    sig.confidence = float("nan")
    sig.dynamic_size_multiplier = float("nan")
    accepted, _ = pipe.process("AAPL", raw, [sig], Regime.TREND_UP)
    assert accepted and math.isfinite(accepted[0].score)
    assert accepted[0].score <= 1.70  # expectancy clamped, conf NaN -> 0
    assert 0.30 <= accepted[0].dynamic_size_multiplier <= 1.0


def test_enrich_required_columns_and_fingerprint():
    df = enrich(make_bars(120))
    assert is_enriched(df)
    for col in ("bb_mid", "bb_upper", "vwap_std", "vol_sma20", "ret_1"):
        assert col in df.columns
    partial = df.drop(columns=["bb_upper"])
    assert not is_enriched(partial)
    mutated = df.copy()
    mutated.attrs["_enrich_fp"] = df.attrs.get("_enrich_fp")
    mutated.iloc[-3, mutated.columns.get_loc("volume")] *= 10
    assert not is_enriched(mutated)
    assert enrich(None) is None


# --- Gemini cascade ---------------------------------------------------------

def test_gemini_semaphore_cancel_does_not_cool_all_models():
    from app.ai.gemini_agent import GeminiAgentCouncil
    council = GeminiAgentCouncil(api_key="x", model="m1", timeout_sec=5.0)
    council._fallback_models = ["m2"]
    council._max_concurrent_calls = 1

    async def run():
        sem = council._semaphore()
        await sem.acquire()
        task = asyncio.create_task(council._call_gemini({}, label="entry"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        sem.release()
    asyncio.run(run())
    assert council._model_cooldown == {}


def test_gemini_cascade_deadline_bounds_total_latency():
    from app.ai.gemini_agent import GeminiAgentCouncil
    council = GeminiAgentCouncil(api_key="x", model="m1", timeout_sec=0.4)
    council._fallback_models = ["m2", "m3"]
    calls = []

    class SlowClient:
        is_closed = False
        async def post(self, url, json=None, headers=None, timeout=None):
            calls.append(timeout)
            await asyncio.sleep(timeout + 0.05)
            raise TimeoutError()
    council._client = SlowClient()
    start = time.time()
    resp = asyncio.run(council._call_gemini({}, label="entry"))
    assert resp is None
    assert time.time() - start < 1.2  # not 3 x timeout
    assert calls and calls[0] <= 0.5


# --- Tracker validation -----------------------------------------------------

def test_tracker_rejects_negative_fill_and_wrong_side_stop_risk():
    t = PortfolioTracker()
    fill = Fill(order_id="1", symbol="AAPL", side=OrderSide.BUY, qty=-10,
                price=100.0, ts=NOW, strategy="momentum", reason="entry")
    assert t.on_fill(fill) is None and not t.has_lot("AAPL")
    fill.qty = 10
    t.on_fill(fill)
    t.note_stop("AAPL", 105.0)  # wrong side for a long
    assert t._lots["AAPL"].initial_risk_per_share is None
    t.mark_equity(float("nan"), NOW)
    assert t.equity_curve == []


# --- Scanner sector cap -----------------------------------------------------

def test_scanner_live_movers_sector_capped():
    from app.core.scanner import MarketScanner, _MAX_PER_SECTOR
    cands = []
    for i in range(30):
        cands.append({"symbol": f"S{i}", "source": "live", "sector": "crypto",
                      "price": 50.0, "rvol": 2.0, "atr_pct": 3.0,
                      "gap_pct": 2.0, "mom3": 3.0, "intraday_pct": 5.0,
                      "is_gap_mover": True, "is_gainer": True,
                      "is_loser": False, "ranking_stale": False})
    for i in range(30):
        cands.append({"symbol": f"T{i}", "source": "static",
                      "sector": f"sec{i % 6}", "price": 50.0, "rvol": 1.0,
                      "atr_pct": 2.0, "gap_pct": 0.5, "mom3": 1.0,
                      "intraday_pct": 1.0, "is_gap_mover": False,
                      "is_gainer": False, "is_loser": False,
                      "ranking_stale": False})
    selected = MarketScanner._stage2(cands)
    live_selected = [s for s in selected if s.startswith("S")]
    assert len(live_selected) <= _MAX_PER_SECTOR
    assert len(selected) > len(live_selected)  # buckets still fill
