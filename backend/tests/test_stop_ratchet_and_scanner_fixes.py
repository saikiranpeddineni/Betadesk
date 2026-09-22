"""Regression tests for Scanner Stage 1 and Alpaca Stop Ratchet fixes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.core.domain import Position
from app.core.engine import TradingEngine


def test_alpaca_own_working_entries_ignores_stops():
    """Ensure stop orders are NEVER classified as working entries, even if in _meta."""
    broker = object.__new__(AlpacaBroker)
    broker._meta = {
        "entry-1": ("momentum", "buy_signal"),
        "stop-1": ("alpaca", "stop_loss"),
    }
    broker._working_entry_ids = {"entry-1"}

    order_entry = SimpleNamespace(id="entry-1", type=SimpleNamespace(value="limit"))
    order_stop = SimpleNamespace(id="stop-1", type=SimpleNamespace(value="stop"))

    entries = broker._own_working_entries([order_entry, order_stop])
    assert "entry-1" in entries
    assert "stop-1" not in entries


@pytest.mark.asyncio
async def test_alpaca_update_stop_loss_market_price_guard():
    """Ensure update_stop_loss rejects stop prices violating exchange rules against live price."""
    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._own_working_entries = lambda raw: set()

    # Long position: current_price is 50.0, stop_price 50.5 (must be < current_price)
    long_pos = SimpleNamespace(qty="10", current_price="50.0")
    broker._client.get_orders = MagicMock(return_value=[])
    broker._client.get_open_position = MagicMock(return_value=long_pos)

    # Long stop >= current_price must fail pre-flight validation
    res = await broker.update_stop_loss("XYZ", 50.5)
    assert res is False

    # Short position: current_price is 50.0, stop_price 49.5 (must be > current_price)
    short_pos = SimpleNamespace(qty="-10", current_price="50.0")
    broker._client.get_open_position = MagicMock(return_value=short_pos)

    # Short stop <= current_price must fail pre-flight validation
    res_short = await broker.update_stop_loss("XYZ", 49.5)
    assert res_short is False


def test_engine_trail_candidate_market_price_guard():
    """Ensure _trail_candidate never emits stop prices that penetrate the live market."""
    eng = object.__new__(TradingEngine)
    eng._trail_water = {}
    eng._peak_r = {}

    # Long position with market price 100.0
    pos_long = Position(
        symbol="ABC",
        qty=10,
        avg_entry_price=100.0,
        market_price=100.0,
        stop_loss=98.0,
        trail_stop_dist=1.0,
    )
    # If bar_high was 102.0, water=102.0, cand = 101.0 -> but market_price is 100.0 (breached)
    cand = eng._trail_candidate(pos_long, bar_high=102.0, bar_low=99.0)
    assert cand is None  # cand (101.0) >= market_price (100.0) must be discarded

    # Short position with market price 100.0
    pos_short = Position(
        symbol="DEF",
        qty=-10,
        avg_entry_price=100.0,
        market_price=100.0,
        stop_loss=102.0,
        trail_stop_dist=1.0,
    )
    # If bar_low was 98.0, water=98.0, cand = 99.0 -> but market_price is 100.0 (breached)
    cand_short = eng._trail_candidate(pos_short, bar_high=101.0, bar_low=98.0)
    assert cand_short is None  # cand (99.0) <= market_price (100.0) must be discarded


@pytest.mark.asyncio
async def test_scanner_stage1_scoping():
    """Verify that _stage1 nested _check runs without UnboundLocalError."""
    from app.core.scanner import MarketScanner

    scanner = object.__new__(MarketScanner)
    scanner.risk_config = None
    scanner.core_watchlist = ["TEST"]
    scanner.data = MagicMock()
    scanner._fetch_alpaca_movers = AsyncMock(return_value=[])
    scanner._daily_cache = {}

    df_dummy = pd.DataFrame(
        {
            "open": [10.0] * 30,
            "high": [11.0] * 30,
            "low": [9.0] * 30,
            "close": [10.5] * 30,
            "volume": [1_000_000.0] * 30,
        },
        index=pd.date_range(end=datetime.now(UTC), periods=30, freq="D"),
    )
    scanner.data.history = AsyncMock(return_value=df_dummy)

    results = await scanner._stage1(datetime.now(UTC))
    assert len(results) >= 0  # Executes cleanly without UnboundLocalError


@pytest.mark.asyncio
async def test_protect_open_winners_exits_on_floor_breach():
    """Verify that if live market price is already below the profit floor, immediate market exit fires."""
    eng = object.__new__(TradingEngine)
    eng._peak_r = {"SOFI": 2.5}
    eng._banked_1r = set()
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._trail_water = {}

    pos = Position(
        symbol="SOFI",
        qty=1304,
        avg_entry_price=17.40,
        market_price=17.44,  # Live price has already slipped below the 17.46 floor
        stop_loss=17.40,
    )
    lot = SimpleNamespace(initial_risk_per_share=0.04, strategy="rsi2_reversion")
    eng.portfolio = SimpleNamespace(_lots={"SOFI": lot})
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock(return_value=None)
    eng.broker.update_stop_loss = AsyncMock(return_value=True)

    # Floor will be locked at: avg_entry (17.40) + locked_r (1.5) * risk (0.04) = 17.46
    await eng._protect_open_winners([pos], {})
    # Since market_price (17.44) <= floor (17.46), broker.close_position must be triggered immediately
    eng.broker.close_position.assert_awaited_once_with("SOFI", reason="profit_floor_breached")


@pytest.mark.asyncio
async def test_check_synthetic_stops_picks_tightest_stop():
    """Verify that synthetic stop guard evaluates the higher/safer floor between pos.stop_loss and active_stops."""
    eng = object.__new__(TradingEngine)
    eng._active_stops = {"SOFI": 17.46}  # Higher floor
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock(return_value=None)
    eng._drain_fills = AsyncMock(return_value=None)

    # pos.stop_loss is at initial 17.40, live price is 17.44 (breached 17.46, but above 17.40)
    pos = Position(
        symbol="SOFI",
        qty=1304,
        avg_entry_price=17.40,
        market_price=17.44,
        stop_loss=17.40,
    )
    breached = await eng._check_synthetic_stops([pos], {}, datetime.now(UTC))
    assert breached is True
    eng.broker.close_position.assert_awaited_once_with("SOFI", reason="stop_loss")


@pytest.mark.asyncio
async def test_alpaca_submit_auto_heals_base_price_rejection():
    """Ensure AlpacaBroker.submit auto-adjusts stop loss on HTTP 422 base_price geometry rejections."""
    from app.core.domain import OrderRequest, OrderSide, OrderType

    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._meta = {}
    broker._working_entry_ids = set()
    broker._symbol_meta = {}
    broker._trail_meta = {}
    broker._to_order = lambda raw, stop_loss=None, take_profit=None: SimpleNamespace(
        id="order-123", stop_loss=stop_loss, status="submitted"
    )

    first_call_err = Exception(
        '{"base_price":"30.03","code":42210000,"message":"stop_loss.stop_price must be >= base_price + 0.01"}'
    )
    mock_raw = SimpleNamespace(id="raw-123")
    broker._client.submit_order = MagicMock(side_effect=[first_call_err, mock_raw])

    req = OrderRequest(
        symbol="ASST",
        side=OrderSide.SELL,
        qty=617,
        order_type=OrderType.MARKET,
        stop_loss=29.98,
        strategy="bear_momentum",
        reason="EMA9<EMA20 cross below VWAP",
    )

    order = await broker.submit(req)
    assert broker._client.submit_order.call_count == 2
    retry_req = broker._client.submit_order.call_args_list[1][0][0]
    assert retry_req.stop_loss.stop_price >= 30.04
    assert order.stop_loss >= 30.04



