"""Tests for Forensic Parity Fixes (Learnings from Alpha-Bot & Peak).

Validates:
1. Alpaca broker bracket child fills and position snapshots inherit parent strategy
   provenance instead of defaulting to strategy="alpaca".
2. ORB short breakdowns strictly enforce short_volume_z_min to quarantine zero-volume traps.
3. ORB 3-Tier Regime Target Expansion expands targets to 3.5R in confirmed trends
   and secures 0.75R in chop regimes.
4. Risk Manager dynamic conviction sizing scales up high-confidence setups (>= 0.80)
   while preserving loss boundaries.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.core.clock import MarketClock
from app.core.domain import Order, OrderRequest, OrderSide, OrderStatus, OrderType, Position, Regime, Signal, SignalAction
from app.risk.manager import AccountContext, RiskConfig, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts
from app.strategies.orb import OpeningRangeBreakout

ET = ZoneInfo("America/New_York")
UTC = timezone.utc


class TestAlpacaStrategyProvenance(unittest.TestCase):
    """Test AlpacaBroker preserves strategy attribution on fills and positions."""

    @pytest.mark.usefixtures("regular_broker_session")
    def test_bracket_child_strategy_provenance(self):
        # Create broker instance with mocked client
        broker = object.__new__(AlpacaBroker)
        broker.is_paper = True
        broker._client = MagicMock()
        broker._fills = []
        broker._emitted_fill_ids = set()
        broker._emitted_qty = {}
        broker._meta = {}
        broker._working_entry_ids = set()
        broker._symbol_meta = {}
        broker._trail_meta = {}
        broker._order_parent_ids = {}
        broker._symbol_strategies = {}

        # 1. Simulate Order Submission with bracket child legs
        parent_raw = MagicMock()
        parent_raw.id = "parent-123"
        parent_raw.symbol = "MARA"
        parent_raw.side = "sell"
        parent_raw.qty = 1000
        parent_raw.type = "market"
        parent_raw.client_order_id = "s_orb_entry_123"

        stop_leg = MagicMock()
        stop_leg.id = "stop-456"
        stop_leg.type = "stop"

        tp_leg = MagicMock()
        tp_leg.id = "tp-789"
        tp_leg.type = "limit"

        parent_raw.legs = [stop_leg, tp_leg]
        broker._client.submit_order.return_value = parent_raw

        req = OrderRequest(
            symbol="MARA",
            side=OrderSide.SELL,
            qty=1000,
            order_type=OrderType.MARKET,
            strategy="orb",
            reason="ORB Breakdown",
            client_order_id="s_orb_entry_123",
            stop_loss=5.50,
            take_profit=4.80,
        )

        import asyncio
        asyncio.run(broker.submit(req))

        # Check that parent and child IDs are linked
        assert broker._order_parent_ids.get("stop-456") == "parent-123"
        assert broker._order_parent_ids.get("tp-789") == "parent-123"
        assert broker._symbol_strategies.get("MARA") == "orb"

        # 2. Simulate Stop Loss Fill from Alpaca (order object with only child id)
        stop_fill_order = MagicMock()
        stop_fill_order.id = "stop-456"
        stop_fill_order.symbol = "MARA"
        stop_fill_order.type = "stop"
        stop_fill_order.client_order_id = ""

        strat, reason = broker._fill_meta(stop_fill_order)
        assert strat == "orb", f"Expected 'orb', got '{strat}'"
        assert reason == "stop_loss", f"Expected 'stop_loss', got '{reason}'"

        # 3. Simulate Take Profit Fill from Alpaca
        tp_fill_order = MagicMock()
        tp_fill_order.id = "tp-789"
        tp_fill_order.symbol = "MARA"
        tp_fill_order.type = "limit"
        tp_fill_order.client_order_id = ""

        strat_tp, reason_tp = broker._fill_meta(tp_fill_order)
        assert strat_tp == "orb", f"Expected 'orb', got '{strat_tp}'"
        assert reason_tp == "take_profit", f"Expected 'take_profit', got '{reason_tp}'"

        # 4. Simulate positions() snapshot recovery
        pos_raw = MagicMock()
        pos_raw.symbol = "MARA"
        pos_raw.qty = "-1000"
        pos_raw.avg_entry_price = "5.25"
        pos_raw.current_price = "5.20"
        broker._client.get_all_positions.return_value = [pos_raw]
        broker._client.get_orders.return_value = []

        positions = asyncio.run(broker.positions())
        assert len(positions) == 1
        assert positions[0].strategy == "orb", f"Expected 'orb', got '{positions[0].strategy}'"


class TestOrbRegimeAndVolumeParity(unittest.TestCase):
    """Test ORB short volume quarantine and 3-tier regime target expansion."""

    def test_short_zero_volume_quarantine(self):
        strat = OpeningRangeBreakout(params={
            "short_volume_z_min": 0.5,
            "avoid_counter_trend_regime": True,
            "min_vol_z": 0.0,
        })
        strat.reset()

        dates = pd.date_range("2026-11-18 09:30", periods=30, freq="1min", tz="America/New_York")
        highs = [52.0] * 30
        lows = [50.0] * 30
        closes = [51.0] * 30
        opens = [51.0] * 30

        # Bar 29 breaks down below 50.0 to 49.20 with zero volume
        closes[-1] = 49.20
        lows[-1] = 49.00
        highs[-1] = 49.50
        opens[-1] = 49.80

        df = pd.DataFrame({
            "open": opens, "high": highs, "low": lows, "close": closes,
            "vwap": [51.5] * 30, "atr14": [0.5] * 30, "vol_z": [0.1] * 30,
            "volume": [5000.0] * 30,
        }, index=dates)

        event, facts = detect_event_and_facts("AMAT", df)
        ctx = StrategyContext(
            position=None,
            equity=100000.0,
            regime=Regime.RANGE,
            now=dates[-1].to_pydatetime(),
            facts=facts,
            event_type=event,
            mover_change_pct=-0.5,
        )
        setattr(ctx, "mover_rvol", 1.0)
        setattr(ctx, "pm_volume", 0.0)

        sig = strat.on_bar(ctx, "AMAT", df)
        assert sig is None, "Zero-volume short breakout should be quarantined by short_volume_z_min!"

    def test_3tier_regime_targets(self):
        strat = OpeningRangeBreakout(params={
            "reward_risk": 2.5,
            "trending_reward_risk": 3.5,
            "chop_reward_risk": 0.75,
            "min_vol_z": 0.0,
            "use_daily_drift_filter": False,
        })
        strat.reset()

        dates = pd.date_range("2026-11-18 09:30", periods=30, freq="1min", tz="America/New_York")
        highs = [52.0] * 30
        lows = [50.0] * 30
        closes = [51.0] * 30
        opens = [50.5] * 30

        # Breakout at 10:00 (bar 29) above 52.0 to 53.50 with strong volume
        closes[-1] = 53.50
        highs[-1] = 53.80
        lows[-1] = 53.00
        opens[-1] = 52.50

        df = pd.DataFrame({
            "open": opens, "high": highs, "low": lows, "close": closes,
            "vwap": [52.5] * 30, "atr14": [0.5] * 30, "vol_z": [1.8] * 29 + [2.5],  # institutional vol satisfies long-confirmation
            "volume": [100000.0] * 30,
        }, index=dates)

        event, facts = detect_event_and_facts("NVDA", df)

        # 1. Trending regime -> 3.5R target
        ctx_trend = StrategyContext(
            position=None,
            equity=100000.0,
            regime=Regime.TREND_UP,
            now=dates[-1].to_pydatetime(),
            facts=facts,
            event_type=event,
            mover_change_pct=2.0,
        )
        setattr(ctx_trend, "mover_rvol", 2.5)
        setattr(ctx_trend, "pm_volume", 50000.0)

        sig_trend = strat.on_bar(ctx_trend, "NVDA", df)
        assert sig_trend is not None, "Valid high-volume breakout in TREND_UP should generate signal"
        risk = sig_trend.price - sig_trend.stop_loss
        expected_target_dist = 3.5 * risk
        actual_target_dist = strat._targets["NVDA"] - sig_trend.price
        assert abs(actual_target_dist - expected_target_dist) < 1e-4, f"Expected 3.5R target {expected_target_dist}, got {actual_target_dist}"

        # 2. Chop regime -> 0.75R target
        strat.reset()
        ctx_chop = StrategyContext(
            position=None,
            equity=100000.0,
            regime=Regime.RANGE,
            now=dates[-1].to_pydatetime(),
            facts=facts,
            event_type=event,
            mover_change_pct=2.0,
        )
        setattr(ctx_chop, "mover_rvol", 2.5)
        setattr(ctx_chop, "pm_volume", 50000.0)

        sig_chop = strat.on_bar(ctx_chop, "NVDA", df)
        assert sig_chop is not None, "Valid breakout in RANGE should generate signal"
        risk_chop = sig_chop.price - sig_chop.stop_loss
        expected_chop_target = 0.75 * risk_chop  # chop scalp target as designed (no clamp lift)
        actual_chop_target = strat._targets["NVDA"] - sig_chop.price
        assert abs(actual_chop_target - expected_chop_target) < 1e-4, f"Expected 0.75R target {expected_chop_target}, got {actual_chop_target}"


class TestDynamicConvictionSizing(unittest.TestCase):
    """Test Risk Manager dynamic conviction sizing expansion."""

    def test_high_conviction_sizing_expansion(self):
        cfg = RiskConfig(
            risk_per_trade_pct=1.5,
            max_dollar_risk=300.0,
            enable_conviction_sizing=True,
        )
        clock = MarketClock()
        rm = RiskManager(cfg, clock)
        actx = AccountContext(
            equity=100000.0,
            cash=50000.0,
            positions=[],
            day_pnl=0.0,
            session_start_equity=100000.0,
            peak_equity=100000.0,
            day_trades_today=0,
        )

        now = datetime(2026, 11, 24, 10, 0, tzinfo=ET)
        dates = pd.date_range("2026-11-24 09:30", periods=30, freq="1min", tz="America/New_York")
        df = pd.DataFrame({
            "open": [5.2] * 30, "high": [5.3] * 30, "low": [5.1] * 30,
            "close": [5.2] * 30, "volume": [10000.0] * 30, "atr14": [0.2] * 30
        }, index=dates)

        # Baseline signal (confidence = 0.60)
        sig_base = Signal(
            symbol="MARA", action=SignalAction.ENTER_SHORT, strategy="orb",
            price=5.20, stop_loss=5.40, take_profit=4.50, confidence=0.60
        )
        dec_base = rm.evaluate_entry(sig_base, actx, df, now=now)
        assert dec_base.approved is True
        assert dec_base.order is not None

        # High-conviction signal (confidence = 0.90)
        sig_high = Signal(
            symbol="MARA", action=SignalAction.ENTER_SHORT, strategy="orb",
            price=5.20, stop_loss=5.40, take_profit=4.50, confidence=0.90
        )
        dec_high = rm.evaluate_entry(sig_high, actx, df, now=now)
        assert dec_high.approved is True
        assert dec_high.order is not None

        # High conviction order qty should be larger than baseline order qty
        assert dec_high.order.qty > dec_base.order.qty, f"High conviction qty {dec_high.order.qty} should exceed baseline qty {dec_base.order.qty}"
