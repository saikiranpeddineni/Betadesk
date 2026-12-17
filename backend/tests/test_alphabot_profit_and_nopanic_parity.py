"""Tests for Alpha-Bot Profit & Anti-Panic Parity (Gates G15-G19)."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.config import RiskConfig, Settings
from app.core.domain import OrderRequest, OrderSide, OrderType, Position, Signal, SignalAction
from app.core.engine import TradingEngine
from app.core.scanner import MarketScanner
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars

ET = ZoneInfo("America/New_York")


@pytest.mark.asyncio
async def test_scanner_full_discovery_default_and_cache_ttl(monkeypatch):
    """G15: Full-universe discovery runs by default in live mode and _daily_cache refreshes after 15m intraday."""
    monkeypatch.delenv("BOT_FULL_DISCOVERY", raising=False)

    df_old = make_bars(10, price=20.0)
    df_new = make_bars(10, price=25.0)
    data_mgr = MagicMock()
    data_mgr.provider = SimpleNamespace(_client=object())
    data_mgr.history = AsyncMock(return_value=df_new)

    scanner = MarketScanner(data_manager=data_mgr, core_watchlist=["NVDA"])
    scanner._full_discovery_movers = AsyncMock(
        return_value=[{"symbol": "USDE", "direction": "gainer", "change_pct": 42.0, "price": 12.5}]
    )
    scanner._snapshot_fallback_movers = AsyncMock(return_value=[])

    # Default (no BOT_FULL_DISCOVERY env var) -> invokes full discovery even if screener raises
    movers = await scanner._fetch_alpaca_movers(datetime.now(UTC))
    assert any(m["symbol"] == "USDE" for m in movers)
    scanner._full_discovery_movers.assert_awaited()

    # Verify 15-minute intraday cache refresh in _stage1
    t_morning = datetime(2026, 11, 25, 10, 0, tzinfo=ET)
    t_midday = t_morning + timedelta(minutes=16)
    scanner._daily_cache[("USDE", t_morning.date())] = (df_old, t_morning)
    scanner._fetch_alpaca_movers = AsyncMock(
        return_value=[{"symbol": "USDE", "direction": "gainer", "change_pct": 42.0, "price": 25.0}]
    )

    await scanner._stage1(t_midday.astimezone(UTC))
    assert isinstance(scanner._daily_cache[("USDE", t_midday.date())], tuple)
    assert scanner._daily_cache[("USDE", t_midday.date())][1] == t_midday


def test_runner_strategies_omit_hard_bracket_take_profit(open_clock):
    """G16: Runner strategies omit hard broker take_profit unless < 1.0R chop scalp or native targets enabled."""
    cfg = RiskConfig(enable_native_bracket_targets=False)
    rm = RiskManager(cfg, open_clock)
    bars = enrich(make_bars(120, price=100.0))
    price = float(bars["close"].iloc[-1])
    stop = price - 2.0
    actx = AccountContext(equity=100_000.0, cash=100_000.0, positions=[], day_pnl=0.0, session_start_equity=100_000.0, peak_equity=100_000.0, day_trades_today=0, is_paper=True)

    # 3.5R ORB trend signal -> broker take_profit must be None (uncapped runner)
    orb_trend = Signal(
        symbol="NVDA",
        action=SignalAction.ENTER_LONG,
        confidence=0.80,
        strategy="orb",
        reason="ORB 3.5R trend",
        price=price,
        stop_loss=stop,
        take_profit=price + 7.0,
    )
    dec_trend = rm.evaluate_entry(orb_trend, actx, bars, now=MID_SESSION)
    assert dec_trend.approved, dec_trend.reason
    assert dec_trend.order.take_profit is None

    # 0.75R ORB chop scalp (< 1.0R) -> preserves tight chop take_profit
    orb_chop = Signal(
        symbol="AMD",
        action=SignalAction.ENTER_LONG,
        confidence=0.75,
        strategy="orb",
        reason="ORB 0.75R chop",
        price=price,
        stop_loss=stop,
        take_profit=price + 1.5,
    )
    dec_chop = rm.evaluate_entry(orb_chop, actx, bars, now=MID_SESSION)
    assert dec_chop.approved, dec_chop.reason
    assert dec_chop.order.take_profit == pytest.approx(round(price + 1.5, 2), abs=0.01)


@pytest.mark.asyncio
async def test_hold_full_size_until_2r_scale_out(monkeypatch):
    """G17: Settings defaults bot_scale_out_target_r=2.0, holding 100% shares at +1.2R and scaling at +2.0R."""
    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_SCALE_OUT_TARGET_R", raising=False)
    monkeypatch.delenv("BOT_MIN_BANK_PROFIT_USD", raising=False)

    s = Settings(bot_bank_1r=True, bot_all_or_nothing_exit=False, enable_ai_agent_gate=False)
    assert s.bot_scale_out_target_r == 2.0

    b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
    eng = object.__new__(TradingEngine)
    eng.broker = b
    eng.settings = s
    eng.risk_config = s.risk_config()
    eng.portfolio = MagicMock()
    eng.portfolio.has_lot.return_value = True
    eng.portfolio._lots = {"SYM": SimpleNamespace(initial_risk_per_share=2.0, strategy="orb")}
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._scaled_out_symbols = set()
    eng._harvest_rungs_hit = {}
    eng._runner_extended_symbols = set()
    eng._bank_target_r = {}
    eng._last_harvest_eval_r = {}
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._trail_water = {}
    eng.recent_orders = deque(maxlen=50)
    eng._persist_runtime_state = lambda: None
    eng._drain_fills = AsyncMock(return_value=None)
    eng.gemini_council = None
    eng.db = MagicMock()

    t0 = MID_SESSION
    b.update_price("SYM", 100.0, t0)
    entry = await b.submit(
        OrderRequest(
            symbol="SYM",
            side=OrderSide.BUY,
            qty=100,
            order_type=OrderType.MARKET,
            stop_loss=98.0,
            strategy="orb",
            reason="entry",
        )
    )
    eng.recent_orders.appendleft(entry)

    # At +1.2R (102.40): must hold 100% (100 shares), NO premature 1R dump
    bar_12 = {"open": 101.5, "high": 102.4, "low": 101.0, "close": 102.4, "volume": 10_000, "atr14": 0.5}
    b.process_bar("SYM", bar_12, t0 + timedelta(minutes=1))
    await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([bar_12])})
    assert (await b.positions())[0].qty == pytest.approx(100.0)

    # At +2.1R (104.20): banks 1/3 (67-share runner rides for tail capture)
    bar_21 = {"open": 103.0, "high": 104.2, "low": 102.8, "close": 104.2, "volume": 10_000, "atr14": 0.5}
    b.process_bar("SYM", bar_21, t0 + timedelta(minutes=2))
    await eng._protect_open_winners(await b.positions(), {"SYM": pd.DataFrame([bar_21])})
    assert (await b.positions())[0].qty == pytest.approx(67.0)
    assert 2.0 in eng._harvest_rungs_hit.get("SYM", set())


@pytest.mark.asyncio
async def test_anti_panic_blocks_early_and_green_time_cuts():
    """G18: Anti-panic mode prevents 10m VWAP cuts and green/flat time-stop cutouts, only cutting deeply stalled losers."""
    s = Settings(bot_time_stop_min=30.0)
    assert s.enable_anti_panic_mode is True
    assert RiskConfig().enable_anti_panic_mode is True

    eng = object.__new__(TradingEngine)
    eng.settings = s
    eng.risk_config = s.risk_config()
    eng.broker = MagicMock()
    eng.gemini_council = None
    eng._drain_fills = AsyncMock(return_value=None)
    eng._close_position_and_record = AsyncMock(return_value=None)

    now = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)

    # 1. 11m old, -0.10R VWAP dip -> must NOT panic cut
    eng._peak_r = {"HOLD1": 0.10}
    pos1 = Position(symbol="HOLD1", qty=100, avg_entry_price=50.0, market_price=49.80, stop_loss=48.0)
    lot1 = SimpleNamespace(initial_risk_per_share=2.0, strategy="orb", entry_ts=now - timedelta(minutes=11))
    eng.portfolio = SimpleNamespace(_lots={"HOLD1": lot1})
    closed1 = await eng._apply_time_stops([pos1], now, {"HOLD1": pd.DataFrame([{"vwap": 50.10, "close": 49.80}])})
    assert closed1 is False
    eng._close_position_and_record.assert_not_called()

    # 2. 36m old, +0.05R green consolidation -> must NOT cut
    eng._peak_r = {"HOLD2": 0.20}
    pos2 = Position(symbol="HOLD2", qty=100, avg_entry_price=100.0, market_price=100.10, stop_loss=98.0)
    lot2 = SimpleNamespace(initial_risk_per_share=2.0, strategy="orb", entry_ts=now - timedelta(minutes=36))
    eng.portfolio = SimpleNamespace(_lots={"HOLD2": lot2})
    closed2 = await eng._apply_time_stops([pos2], now, {"HOLD2": pd.DataFrame([{"vwap": 100.0, "close": 100.10}])})
    assert closed2 is False
    eng._close_position_and_record.assert_not_called()

    # 3. 20m old, -0.50R deeply stalled loser -> MUST cut
    eng._peak_r = {"STALL": 0.10}
    pos3 = Position(symbol="STALL", qty=100, avg_entry_price=50.0, market_price=49.00, stop_loss=48.0)
    lot3 = SimpleNamespace(initial_risk_per_share=2.0, strategy="momentum", entry_ts=now - timedelta(minutes=20))
    eng.portfolio = SimpleNamespace(_lots={"STALL": lot3})
    closed3 = await eng._apply_time_stops([pos3], now, {"STALL": pd.DataFrame([{"vwap": 50.10, "close": 49.00}])})
    assert closed3 is True
    eng._close_position_and_record.assert_awaited_once()


@pytest.mark.asyncio
async def test_anti_panic_consolidation_and_runner_breathing_room(monkeypatch):
    """G19: Runner strategies receive wide 1.5R/1.5x ATR trailing breathing room instead of tight chop clamping."""
    monkeypatch.delenv("BOT_ALL_OR_NOTHING_EXIT", raising=False)
    monkeypatch.delenv("BOT_BANK_1R", raising=False)
    monkeypatch.delenv("BOT_RUNNER_LADDER", raising=False)

    eng = object.__new__(TradingEngine)
    eng.settings = Settings(
        bot_runner_ladder=True,
        bot_bank_1r=False,
        bot_ladder_arm_r=1.5,
        bot_ladder_buffer_r=1.0,
        enable_ai_agent_gate=False,
    )
    eng.risk_config = eng.settings.risk_config()
    eng._peak_r = {"NVDA": 2.0}
    eng._runner_extended_symbols = set()
    eng._bank_target_r = {}
    eng._banked_1r = set()
    eng._scaled_out_symbols = set()
    eng._harvest_rungs_hit = {}
    eng._last_harvest_eval_r = {}
    eng._active_stops = {"NVDA": 98.0}
    eng._floor_requested = {}
    eng._trail_water = {}
    eng.recent_orders = deque(maxlen=50)
    eng.gemini_council = None
    eng._persist_runtime_state = lambda: None
    eng.portfolio = SimpleNamespace(_lots={"NVDA": SimpleNamespace(initial_risk_per_share=2.0, strategy="orb")})
    eng.broker = MagicMock()
    eng.broker.update_stop_loss = AsyncMock(return_value=True)

    pos = Position(symbol="NVDA", qty=100, avg_entry_price=100.0, market_price=104.0, stop_loss=98.0)
    # ATR = 2.0 -> 1.5 * ATR = 3.0 (1.5R), so at peak_r = 2.0R, locked_r = max(1.0, 2.0 - 1.5) = 1.0R (stop=102.00)
    # Without runner breathing room, tight chop ratchet at 2.0R clamps to 0.70 * 2.0R = 1.40R (stop=102.80)
    bar_df = pd.DataFrame([{"open": 103.5, "high": 104.2, "low": 103.0, "close": 104.0, "atr14": 2.0}])
    await eng._protect_open_winners([pos], {"NVDA": bar_df})

    eng.broker.update_stop_loss.assert_awaited_once()
    call_args = eng.broker.update_stop_loss.call_args[0]
    assert call_args[0] == "NVDA"
    # [MODIFIED 2026-12-17]: Extended-runner 2.0R tier locks 65% (1.30R -> 102.60)
    # [PREVIOUS CODE - PRESERVED]:
    # assert call_args[1] == pytest.approx(102.0, abs=0.01)
    # [NEW CODE]:
    # [MODIFIED 2026-12-17]: bar high=104.2 -> peak_r=2.10R, 65% tier locks 1.365R -> 102.73
    # [PREVIOUS CODE - PRESERVED]:
    # assert call_args[1] == pytest.approx(102.60, abs=0.01)
    # [NEW CODE]:
    assert call_args[1] == pytest.approx(102.73, abs=0.01)
