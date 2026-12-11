"""Targeted hardening unit tests for Milestone M1 (Requirements R1 and R4).

Verifies:
1. Breakeven arms at calibrated 1.35R in settings (and falls back to 1.0R when settings is None).
2. 0.35R pullbacks at 1.7R do not choke decoupled runners.
3. EOD flatten quiescence window pre-cancels open orders, awaits quiescence, and flattens residual quantities.
"""

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.config import RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import AccountSnapshot, Order, OrderRequest, OrderSide, OrderStatus, OrderType, Position
from app.core.engine import EngineState, TradingEngine
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import RiskManager

NOW = datetime(2026, 11, 11, 15, 30, tzinfo=UTC)


def _bar(o, h, l, c, v=1000.0, atr=1.0):
    return {"open": o, "high": h, "low": l, "close": c, "volume": v, "atr14": atr}


class _MockDb:
    def __init__(self):
        self.settings = {}

    def equity_history(self, mode, limit=1000):
        return []

    def get_last_strategy(self, *a, **k):
        return None

    def recent_trades(self, mode, limit=500):
        return []

    def recent_orders(self, mode, limit=200):
        return []

    def save_trade(self, *a, **k):
        pass

    def save_order(self, *a, **k):
        pass

    def get_setting(self, key, default=None, mode=None):
        return self.settings.get(f"{mode}:{key}", default)

    def set_setting(self, key, value, mode=None):
        self.settings[f"{mode}:{key}"] = value


def _mk_engine(broker, settings=None) -> TradingEngine:
    eng = object.__new__(TradingEngine)
    eng.broker = broker
    eng.data = SimpleNamespace(poll=AsyncMock(return_value={}))
    eng.pipeline = SimpleNamespace(process=lambda *a, **k: ([], []))
    eng.portfolio = PortfolioTracker()
    eng.clock = MarketClock(always_open=True)
    eng.risk = RiskManager(RiskConfig(), eng.clock)
    eng.db = _MockDb()
    eng.publish = lambda *_a, **_k: None
    eng.insights = SimpleNamespace(
        on_signal=lambda *a, **k: SimpleNamespace(model_dump=lambda mode=None: {}),
        on_performance=lambda stats, day_pnl: SimpleNamespace(model_dump=lambda mode=None: {}),
    )
    eng.mode = "paper"
    eng.state = EngineState.RUNNING
    eng.scanner = None
    eng.premarket_engine = None
    eng.silent = True
    eng.watchlist = []
    eng._tick_count = 0
    eng._macro_snapshot = None
    eng._last_scan_time = None
    eng._scanner_refresh_sec = 60
    eng._last_premarket_briefing_date = None
    eng.recent_orders = deque()
    eng._trail_water = {}
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._bank_target_r = {}
    eng._runner_extended_symbols = set()
    eng._last_harvest_eval_r = {}
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._scaled_out_symbols = set()
    eng._last_exits = {}
    eng._session_ticker_losses = {}
    eng._trades_since_insight = 0
    eng._flattened_sessions = set()
    eng._bar_history = {}
    eng._subscribed_symbols = set()
    eng.settings = settings
    return eng


@pytest.mark.asyncio
async def test_breakeven_arms_at_calibrated_1_35_r_in_settings(monkeypatch):
    """Verify that Settings defaults bot_be_arm_r to 1.35 and engine respects 1.35R arming threshold."""
    # Ensure no environment override
    monkeypatch.delenv("BOT_BE_ARM_R", raising=False)

    # 1. Config contract verification: Field default in model definition must be 1.35
    assert Settings.model_fields["bot_be_arm_r"].default == 1.35, "Settings bot_be_arm_r field default must be 1.35R"
    settings = Settings(_env_file=None)
    assert settings.bot_be_arm_r == 1.35, "Settings instance without env override must default to 1.35R"

    # 2. Engine behavior with settings (configured live/paper environment)
    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng = _mk_engine(b, settings=settings)

    # Entry: 100.0, Stop: 98.0 -> Risk = $2.00
    pos = Position(symbol="ARM", qty=10, avg_entry_price=100.0, market_price=102.4, stop_loss=98.0)
    lot = SimpleNamespace(strategy="orb", initial_risk_per_share=2.0, entry_ts=NOW)
    eng.portfolio._lots["ARM"] = lot

    # +1.20R ($102.40): peak_r is 1.20 < 1.35. Breakeven must NOT arm.
    df_12 = pd.DataFrame([_bar(100.0, 102.4, 100.0, 102.4)])
    await eng._protect_open_winners([pos], {"ARM": df_12})
    assert eng._active_stops.get("ARM") is None or eng._active_stops.get("ARM") == 98.0
    assert pos.stop_loss == 98.0

    # +1.35R ($102.70): peak_r is 1.35 >= 1.35. Breakeven arms, moving stop to entry (100.0).
    pos.market_price = 102.7
    df_135 = pd.DataFrame([_bar(102.0, 102.7, 101.9, 102.7)])
    await eng._protect_open_winners([pos], {"ARM": df_135})
    assert eng._active_stops.get("ARM") == 100.00, "Stop must ratchet to breakeven once +1.35R is reached"

    # 3. Backward compatibility: when settings is None (pure unit test fixtures without settings)
    eng_unset = _mk_engine(b, settings=None)
    pos_unset = Position(symbol="UNSET", qty=10, avg_entry_price=100.0, market_price=101.9, stop_loss=98.0)
    eng_unset.portfolio._lots["UNSET"] = SimpleNamespace(strategy="orb", initial_risk_per_share=2.0, entry_ts=NOW)

    # +0.95R ($101.90): does not arm with 1.0R fallback
    df_095 = pd.DataFrame([_bar(100.0, 101.9, 100.0, 101.9)])
    await eng_unset._protect_open_winners([pos_unset], {"UNSET": df_095})
    assert eng_unset._active_stops.get("UNSET") is None or eng_unset._active_stops.get("UNSET") == 98.0

    # +1.00R ($102.00): arms with 1.0R fallback
    pos_unset.market_price = 102.0
    df_100 = pd.DataFrame([_bar(101.5, 102.0, 101.5, 102.0)])
    await eng_unset._protect_open_winners([pos_unset], {"UNSET": df_100})
    assert eng_unset._active_stops.get("UNSET") == 100.00, "Fallback without settings must arm at 1.0R"


@pytest.mark.asyncio
async def test_runner_decoupling_survives_0_35_r_pullback_at_1_7_r(monkeypatch):
    """Verify that all banked/scaled trades decouple breathing room (1.5R buffer) and survive 0.35R pullbacks at 1.7R."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.0")
    monkeypatch.setenv("BOT_RUNNER_TRAIL_BUFFER_R", "1.50")

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng = _mk_engine(b)

    # Position: Entry 100.0, Stop 99.0 (Risk = $1.00/sh)
    pos = Position(symbol="RUNNER", qty=50, avg_entry_price=100.0, market_price=101.7, stop_loss=99.0, partial_exit_hit=True)
    lot = SimpleNamespace(strategy="orb", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["RUNNER"] = lot

    # Bar 1: Peaks at 1.70R ($101.70)
    df_peak = pd.DataFrame([_bar(100.5, 101.70, 100.4, 101.70, atr=0.8)])
    await eng._protect_open_winners([pos], {"RUNNER": df_peak})

    # For decoupled runner:
    # min_runner_floor_r = max(1.0, 0.0) = 1.0R
    # runner_buf_r = 1.50R
    # locked_r = max(1.0, 1.70 - 1.50) = 1.0R
    # Floor price = 100.0 + 1.0 * 1.0 = 101.00
    assert eng._active_stops.get("RUNNER") == 101.00, "Decoupled runner stop floor must be locked at +1.0R"

    # Bar 2: Normal 1-minute 0.35R pullback from 1.70R to 1.35R ($101.35)
    pos.market_price = 101.35
    df_pullback = pd.DataFrame([_bar(101.70, 101.70, 101.35, 101.35, atr=0.8)])
    await eng._protect_open_winners([pos], {"RUNNER": df_pullback})

    # Assert active stop remains 101.00 (does not choke the runner)
    assert eng._active_stops.get("RUNNER") == 101.00
    # Market price 101.35 is safely above the 101.00 stop
    assert pos.market_price > eng._active_stops["RUNNER"], "Pullback to 1.35R must not breach decoupled floor"


@pytest.mark.asyncio
async def test_eod_quiescence_window_cancels_before_close():
    """Verify that EOD flatten strictly executes Cancel-Before-Close with quiescence polling and fill draining."""
    call_log = []

    class MockBroker:
        def __init__(self):
            self._open_orders = [
                Order(id="stop_leg_1", symbol="AAPL", side=OrderSide.SELL, qty=100, order_type=OrderType.LIMIT, status=OrderStatus.SUBMITTED),
                Order(id="target_leg_2", symbol="AAPL", side=OrderSide.SELL, qty=100, order_type=OrderType.LIMIT, status=OrderStatus.SUBMITTED),
                Order(id="entry_leg_3", symbol="MSFT", side=OrderSide.BUY, qty=50, order_type=OrderType.LIMIT, status=OrderStatus.SUBMITTED),
            ]
            self._positions = [
                Position(symbol="AAPL", qty=100, avg_entry_price=150.0, market_price=155.0, stop_loss=148.0)
            ]
            self.is_paper = True

        async def account(self):
            return AccountSnapshot(equity=100_000, cash=100_000, buying_power=200_000)

        async def cancel_all(self):
            call_log.append("cancel_all")
            self._open_orders.clear()
            return 2

        async def cancel(self, order_id):
            call_log.append(f"cancel:{order_id}")
            self._open_orders = [o for o in self._open_orders if o.id != order_id]
            return True

        async def open_orders(self):
            call_log.append("open_orders")
            return list(self._open_orders)

        async def positions(self):
            call_log.append("positions")
            return list(self._positions)

        async def close_position(self, symbol, reason="manual"):
            call_log.append(f"close_position:{symbol}:{reason}")
            self._positions = [p for p in self._positions if p.symbol != symbol]
            return Order(id="close_mkt_1", symbol=symbol, side=OrderSide.SELL, qty=100, order_type=OrderType.MARKET, status=OrderStatus.FILLED)

        def drain_fills(self):
            call_log.append("drain_fills")
            return []

        async def update_stop_loss(self, symbol, stop_price):
            return True

    mock_b = MockBroker()
    eng = _mk_engine(mock_b)

    # Mock should_flatten to True (simulating 15:57 ET EOD window)
    eng.risk.should_flatten = MagicMock(return_value=True)

    # Drain fills mock hook on engine
    orig_drain_fills = eng._drain_fills
    async def _logged_drain_fills(now):
        call_log.append("engine_drain_fills")
        return await orig_drain_fills(now)
    eng._drain_fills = _logged_drain_fills

    now_eod = datetime(2026, 11, 11, 15, 57, tzinfo=UTC)

    # Call _tick with EOD window active
    await eng._tick(now_eod)

    # Verify deterministic sequence:
    # 1. entry legs cancelled BEFORE any close_position (protective legs
    # stay live until close_position cancels them itself)
    assert any(c.startswith("cancel:") for c in call_log)
    assert any(c.startswith("close_position:AAPL") for c in call_log)
    cancel_idx = next(i for i, c in enumerate(call_log) if c.startswith("cancel:"))
    close_idx = next(i for i, c in enumerate(call_log) if c.startswith("close_position:AAPL"))
    assert cancel_idx < close_idx, "entry-leg cancel must precede close_position"

    # 2. open_orders polled for quiescence between cancel and close
    open_ords_indices = [i for i, c in enumerate(call_log) if c == "open_orders"]
    assert any(cancel_idx < oi < close_idx for oi in open_ords_indices), "Quiescence polling must occur between cancel and close"

    # 3. engine_drain_fills executed to catch in-flight fills
    drain_indices = [i for i, c in enumerate(call_log) if c == "engine_drain_fills"]
    assert any(cancel_idx < di <= close_idx for di in drain_indices), "Fill draining must synchronize before position closure"

    # 4. Session recorded as flattened
    session_date = eng.clock.session_date(now_eod)
    assert session_date in eng._flattened_sessions, "Session date must be recorded in _flattened_sessions"

    # 5. Position successfully flattened
    remaining = await mock_b.positions()
    assert len(remaining) == 0, "All residual positions must be confirmed flat"
