"""Tests for panic exit fixes, premature profit preservation, and win cooldown."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderRequest, OrderSide, OrderType, Position, Signal, SignalAction, TradeRecord
from app.core.engine import TradingEngine
from app.risk.manager import AccountContext, RiskDecision, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.rsi_reversion import Rsi2Reversion

NOW = datetime(2026, 9, 14, 15, 0, tzinfo=UTC)


def _make_bars(n=80, base=100.0, rsi2_val=85.0, atr_val=1.0):
    idx = pd.date_range(start="2026-09-14 14:00", periods=n, freq="1min", tz="UTC")
    df = pd.DataFrame(
        {
            "open": [base] * n,
            "high": [base + 0.5] * n,
            "low": [base - 0.5] * n,
            "close": [base] * n,
            "volume": [5000.0] * n,
            "rsi2": [rsi2_val] * n,
            "ema20": [base - 0.2] * n,
            "ema50": [base - 0.5] * n,
            "vwap": [base - 0.3] * n,
            "atr14": [atr_val] * n,
        },
        index=idx,
    )
    return df


def test_rsi_reversion_does_not_panic_exit_on_early_noise():
    """Verify that RSI(2) normalization does NOT exit at +1.0R, preserving winners for >= 1.75R."""
    strat = Rsi2Reversion()
    atr = 2.0
    entry_px = 100.0

    # Long position with entry 100.0
    pos = Position(
        symbol="CRM",
        qty=100,
        avg_entry_price=entry_px,
        market_price=102.0,
        strategy="rsi2_reversion",
    )
    ctx = StrategyContext(
        position=pos,
        equity=100_000.0,
        regime=None,
        now=NOW,
    )

    # 1. Price is at 102.20 (profit_dist = 2.20 = 1.1 ATR < 1.75 ATR target)
    # Even though RSI(2) is at 90 (overbought), trade must NOT panic exit!
    df_early = _make_bars(n=80, base=102.20, rsi2_val=90.0, atr_val=atr)
    sig_early = strat.on_bar(ctx, "CRM", df_early)
    assert sig_early is None, "Early RSI normalization below 1.75R must be ignored to let runners develop"

    # 2. Price reaches 103.60 (profit_dist = 3.60 = 1.8 ATR >= 1.75 ATR target)
    # Now RSI(2) normalization triggers legitimate harvest
    df_target = _make_bars(n=80, base=103.60, rsi2_val=90.0, atr_val=atr)
    sig_target = strat.on_bar(ctx, "CRM", df_target)
    assert sig_target is not None
    assert sig_target.action == SignalAction.EXIT
    assert "RSI(2) profit normalization" in sig_target.reason


def test_universal_win_cooldown_prevents_immediate_ticker_churn():
    """Verify that winning trades enforce a 15-minute cooldown on the symbol to eliminate churn."""
    cfg = RiskConfig(
        symbol_cooldown_minutes=15,
        symbol_win_cooldown_minutes=15,
    )
    rm = RiskManager(cfg, MarketClock(always_open=True))

    def _make_trade(pnl, r_mult):
        return TradeRecord(
            symbol="AMD",
            side="long",
            qty=50,
            entry_price=100.0,
            exit_price=102.0 if pnl > 0 else (98.0 if pnl < 0 else 100.0),
            entry_at=NOW,
            exit_at=NOW,
            pnl=pnl,
            pnl_pct=2.0 if pnl > 0 else -2.0,
            r_multiple=r_mult,
            strategy="rsi2_reversion",
        )

    # 1. Winning trade (+2.0R, +$100)
    rm.on_trade_closed(_make_trade(100.0, 2.0), now=NOW)
    # Symbol must be in cooldown 5 mins later
    assert rm.is_symbol_in_cooldown("AMD", NOW + timedelta(minutes=5)) is True
    # Cooldown clears after 16 mins
    assert rm.is_symbol_in_cooldown("AMD", NOW + timedelta(minutes=16)) is False

    # 2. Scratch trade (0.0R, $0.0) must NOT trigger win or loss cooldown
    rm_scratch = RiskManager(cfg, MarketClock(always_open=True))
    rm_scratch.on_trade_closed(_make_trade(0.0, 0.0), now=NOW)
    assert rm_scratch.is_symbol_in_cooldown("AMD", NOW + timedelta(minutes=1)) is False


def test_max_order_shares_ceiling():
    """Verify that lower-priced stocks with small stop distances are capped by max_order_shares."""
    cfg = RiskConfig(
        risk_per_trade_pct=0.35,  # $350 on $100k
        max_order_shares=1500,
    )
    rm = RiskManager(cfg, MarketClock(always_open=True))

    ctx = AccountContext(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
    )

    # $10.00 stock with 0.10 stop distance (planned risk = $350 / 0.10 = 3,500 shares)
    sig = Signal(
        symbol="ATEC",
        action=SignalAction.ENTER_LONG,
        price=10.00,
        stop_loss=9.90,
        take_profit=10.50,
        confidence=0.8,
        strategy="rsi2_reversion",
    )
    df = _make_bars(n=40, base=10.0, atr_val=0.20)

    decision = rm.evaluate_entry(sig, ctx, df)
    assert decision.approved is True
    assert decision.order is not None
    # Must be capped at max_order_shares (1500), NOT 3,500 shares
    assert decision.order.qty == 1500


@pytest.mark.asyncio
async def test_profit_floor_breach_precision():
    """Verify that market price exactly at floor does not trigger false breach, but price below does."""
    eng = object.__new__(TradingEngine)
    eng._peak_r = {"SOFI": 2.5}
    eng._banked_1r = set()
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._trail_water = {}

    lot = SimpleNamespace(initial_risk_per_share=0.04, strategy="rsi2_reversion")
    eng.portfolio = SimpleNamespace(_lots={"SOFI": lot})
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock(return_value=None)
    eng.broker.update_stop_loss = AsyncMock(return_value=True)

    # Floor will calculate at 17.46 (17.40 entry + 1.5R * 0.04 risk)
    # Case A: Market price is exactly 17.46 (at the floor). Must NOT trigger market close!
    pos_at_floor = Position(
        symbol="SOFI",
        qty=1000,
        avg_entry_price=17.40,
        market_price=17.46,
        stop_loss=17.40,
    )
    await eng._protect_open_winners([pos_at_floor], {})
    eng.broker.close_position.assert_not_called()

    # Case B: Market price slips strictly below floor (17.44 < 17.46 - 0.005). Must trigger market close!
    eng._floor_requested.clear()
    pos_below_floor = Position(
        symbol="SOFI",
        qty=1000,
        avg_entry_price=17.40,
        market_price=17.44,
        stop_loss=17.40,
    )
    await eng._protect_open_winners([pos_below_floor], {})
    eng.broker.close_position.assert_awaited_once_with("SOFI", reason="profit_floor_breached")
