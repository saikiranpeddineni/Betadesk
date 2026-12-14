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
    assert not res and res.status.value == 'rejected_geometry'

    # Short position: current_price is 50.0, stop_price 49.5 (must be > current_price)
    short_pos = SimpleNamespace(qty="-10", current_price="50.0")
    broker._client.get_open_position = MagicMock(return_value=short_pos)

    # Short stop <= current_price must fail pre-flight validation
    res_short = await broker.update_stop_loss("XYZ", 49.5)
    assert not res_short


@pytest.mark.asyncio
async def test_alpaca_update_stop_loss_heals_order_already_replaced():
    """Ensure update_stop_loss auto-heals when Alpaca returns 42210000 'order already replaced'."""
    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._own_working_entries = lambda raw: set()
    broker._meta = {}

    # Short position on HOOD: qty -33, market price 112.00, target stop 113.35 (> market price)
    short_pos = SimpleNamespace(qty="-33", current_price="112.00")
    broker._client.get_open_position = MagicMock(return_value=short_pos)

    # Mock an initial open stop order with id "stale-order-1"
    stale_order = SimpleNamespace(id="stale-order-1", type="stop", side="buy", qty="33", stop_price="114.00")

    # 1st call to get_orders returns stale_order
    # 2nd call to get_orders (fresh query in Case 3) returns a newly created order already at 113.35
    replaced_order = SimpleNamespace(id="new-order-2", type="stop", side="buy", qty="33", stop_price="113.35")
    broker._client.get_orders = MagicMock(side_effect=[[stale_order], [replaced_order]])

    # replace_order_by_id raises the exact Alpaca exception reported by user
    broker._client.replace_order_by_id = MagicMock(
        side_effect=Exception('{"code":42210000,"message":"order already replaced"}')
    )

    res = await broker.update_stop_loss("HOOD", 113.35)
    assert res.ok, 'Failed to auto-heal order already replaced'

    # Also test scenario where fresh order query does NOT have 113.35 yet -> cancels & submits clean stop
    unrelated_order = SimpleNamespace(id="old-bracket-1", type="stop", side="buy", qty="33", stop_price="115.00")
    broker._client.get_orders = MagicMock(side_effect=[[stale_order], [unrelated_order]])
    broker._client.cancel_order_by_id = MagicMock()
    broker._client.get_order_by_id.side_effect = [
        SimpleNamespace(status="pending_cancel"),
        SimpleNamespace(status="canceled"),
    ]
    broker._client.get_open_position.side_effect = [
        short_pos,
        SimpleNamespace(qty="-20", current_price="112.00", qty_available="20"),
    ]
    broker._client.submit_order = MagicMock(return_value=SimpleNamespace(id="clean-stop-3"))

    res2 = await broker.update_stop_loss("HOOD", 113.35)
    assert res2.ok
    broker._client.cancel_order_by_id.assert_called_with("old-bracket-1")
    assert broker._client.get_order_by_id.call_count == 2
    broker._client.submit_order.assert_called_once()
    assert broker._client.submit_order.call_args.args[0].qty == 20


@pytest.mark.asyncio
async def test_alpaca_update_stop_loss_heals_market_price_clash():
    """Ensure update_stop_loss auto-heals when Alpaca returns 42210000 stop price geometry violations."""
    from alpaca.trading.requests import ReplaceOrderRequest

    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._own_working_entries = lambda raw: set()
    broker._meta = {}

    # Short position on UAL: qty -10, live price was thought to be 103.20, requesting stop 103.26
    short_pos = SimpleNamespace(qty="-10", current_price="103.20")
    broker._client.get_open_position = MagicMock(return_value=short_pos)

    stale_order = SimpleNamespace(id="ual-stop-1", type="stop", side="buy", qty="10", stop_price="104.00")
    broker._client.get_orders = MagicMock(return_value=[stale_order])

    # 1st call fails with Alpaca's live market_price = 103.32
    err_422 = Exception('{"code":42210000,"market_price":"103.32","message":"stop price must be greater than current price","stop_price":"103.26"}')
    mock_res = SimpleNamespace(id="ual-stop-healed")
    broker._client.replace_order_by_id = MagicMock(side_effect=[err_422, mock_res])

    res = await broker.update_stop_loss("UAL", 103.26)
    assert res.ok
    assert broker._client.replace_order_by_id.call_count == 2
    retry_req = broker._client.replace_order_by_id.call_args_list[1][0][1]
    assert retry_req.stop_price >= 103.37  # live 103.32 + 0.05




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
@pytest.mark.parametrize("second_base", [None, 30.10])
@pytest.mark.usefixtures("regular_broker_session")
async def test_alpaca_submit_auto_heals_base_price_rejection(second_base):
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
    responses = [first_call_err]
    if second_base is not None:
        responses.append(Exception(
            f'{{"base_price":"{second_base}","code":42210000,'
            '"message":"stop_loss.stop_price must be >= base_price + 0.01"}'
        ))
    broker._client.submit_order = MagicMock(side_effect=[*responses, mock_raw])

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
    assert broker._client.submit_order.call_count == len(responses) + 1
    retry_req = broker._client.submit_order.call_args.args[0]
    assert retry_req.stop_loss.stop_price >= (second_base or 30.03) + 0.01
    assert order.stop_loss == retry_req.stop_loss.stop_price


@pytest.mark.asyncio
@pytest.mark.usefixtures("regular_broker_session")
async def test_alpaca_submit_reports_non_shortable_asset_without_stop_retry(monkeypatch):
    from app.brokers import alpaca
    from app.core.domain import OrderRequest, OrderSide, OrderStatus, OrderType

    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._client.submit_order.side_effect = Exception(
        '{"code":42210000,"message":"asset cannot be sold short"}'
    )
    log = MagicMock()
    monkeypatch.setattr(alpaca, "applog", log)
    order = await broker.submit(OrderRequest(
        symbol="NVD", side=OrderSide.SELL, qty=100,
        order_type=OrderType.MARKET, stop_loss=6.10,
    ))
    assert order.status == OrderStatus.REJECTED
    assert "cannot be sold short" in order.reason
    broker._client.submit_order.assert_called_once()
    log.error.assert_called_once()
    assert "cannot be sold short" in log.error.call_args.args[1]


def test_risk_manager_allows_exploration_size_below_min_risk(open_clock):
    """No-halt: derisked exploration size below min_dollar_risk still trades."""
    from app.config import RiskConfig
    from app.core.domain import Signal, SignalAction
    from app.risk.manager import AccountContext, RiskManager
    from tests.conftest import MID_SESSION, make_bars

    cfg = RiskConfig(
        risk_per_trade_pct=0.75,
        max_dollar_risk=750.0,
        min_dollar_risk=200.0,
        max_position_pct=35.0,
        max_order_shares=500,  # Cap shares to force tiny dollar risk
    )
    rm = RiskManager(cfg, open_clock)

    # 1. BFLY-like setup: $8.00 stock with $0.10 stop distance.
    # Sized shares = min(750/0.10=7500, max_order_shares=500) -> 500 shares.
    # Dollar risk = 500 * $0.10 = $50.00 (< $200.00 floor)
    bars = make_bars(120, price=8.0)
    sig = Signal(
        symbol="BFLY",
        action=SignalAction.ENTER_LONG,
        confidence=0.8,
        strategy="orb",
        reason="test",
        price=8.0,
        stop_loss=7.90,
    )
    ctx = AccountContext(
        equity=90000.0,
        cash=90000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=90000.0,
        peak_equity=90000.0,
        day_trades_today=0,
        is_paper=True,
    )
    decision = rm.evaluate_entry(sig, ctx, bars, now=MID_SESSION)
    assert decision.approved, decision.reason
    assert decision.order.qty >= 1

    # 2. Fully viable setup: AAPL with $2.50 stop distance.
    # Dollar risk = min(90000 * 0.0075 = 675, 750) = 675.
    # Qty = 675 / 2.50 = 270 shares -> actual risk = 270 * 2.50 = $675 (>= $200)
    bars_viable = make_bars(120, price=200.0)
    sig_viable = Signal(
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.8,
        strategy="orb",
        reason="test",
        price=200.0,
        stop_loss=197.50,
    )
    decision_viable = rm.evaluate_entry(sig_viable, ctx, bars_viable, now=MID_SESSION)
    assert decision_viable.approved
    assert decision_viable.order.qty * (200.0 - 197.50) >= 200.0


def test_rsi2_reversion_anti_micro_slicing():
    """Verify rsi2_reversion scales out once by default, then full-exits.

    Research spec: scale_out_half defaults on with a 0.5R profit gate, but
    the scale-out must never repeat (anti-micro-slicing): the next trigger
    is a full EXIT. Opting out of scale_out_half restores the full exit.
    """
    from app.core.domain import Position, SignalAction
    from app.strategies.base import StrategyContext
    from app.strategies.rsi_reversion import Rsi2Reversion
    from tests.conftest import make_bars
    import numpy as np

    strat = Rsi2Reversion()
    bars = make_bars(120, price=100.0)
    bars["rsi2"] = 85.0  # Above 70 exit
    bars["atr14"] = 1.0
    bars["ema50"] = 98.0
    bars.loc[bars.index[-1], "close"] = 100.0  # 2R profit vs 94 stop: clears 0.5R gate

    from datetime import UTC, datetime
    from app.core.domain import Regime

    pos = Position(symbol="AAPL", qty=66, avg_entry_price=96.0, market_price=100.0, stop_loss=94.0, strategy="rsi2_reversion")
    sctx = StrategyContext(
        position=pos,
        equity=100_000.0,
        regime=Regime.TREND_UP,
        now=datetime(2026, 1, 6, 15, 30, tzinfo=UTC),
    )
    # Default scale_out_half is now True (profit gate 0.5R): first trigger
    # banks half, the next consecutive trigger full-exits instead of
    # micro-slicing again.
    assert Rsi2Reversion.default_params["scale_out_half"] is True
    assert Rsi2Reversion.default_params["rsi2_profit_r"] == 0.5
    sig = strat.on_bar(sctx, "AAPL", bars)
    assert sig is not None
    assert sig.action == SignalAction.SCALE_OUT_HALF
    sig_repeat = strat.on_bar(sctx, "AAPL", bars)
    assert sig_repeat is not None
    assert sig_repeat.action == SignalAction.EXIT

    # Explicit opt-out still emits the full EXIT on the first trigger.
    sig_opt_out = Rsi2Reversion({"scale_out_half": False}).on_bar(sctx, "AAPL", bars)
    assert sig_opt_out is not None
    assert sig_opt_out.action == SignalAction.EXIT

    # If scale_out_half is enabled and qty >= 20, first bar scales out half
    strat_scale = Rsi2Reversion({"scale_out_half": True, "rsi2_profit_r": 1.5})
    sig1 = strat_scale.on_bar(sctx, "AAPL", bars)
    assert sig1 is not None
    assert sig1.action == SignalAction.SCALE_OUT_HALF

    # Second consecutive bar: symbol is in _scaled_out, so it CANNOT scale out again! It full exits.
    sig2 = strat_scale.on_bar(sctx, "AAPL", bars)
    assert sig2 is not None
    assert sig2.action == SignalAction.EXIT


def test_engine_trail_incubation_and_proof():
    """Verify that _trail_candidate protects breathing room during incubation and arms at proof."""
    from app.core.domain import OrderSide, Position, utcnow
    from app.core.engine import TradingEngine
    from app.portfolio.tracker import _OpenLot

    eng = object.__new__(TradingEngine)
    eng._trail_water = {}
    eng._peak_r = {}
    eng.settings = SimpleNamespace(bot_trail_after_proof=True, bot_proof_r=0.75, bot_incubation_minutes=5.0)

    # Mock portfolio with an open lot
    lot = _OpenLot(
        qty=100.0,
        avg_price=100.0,
        entry_ts=utcnow(),
        strategy="momentum",
        stop_loss=98.0,
        initial_risk_per_share=2.0,
    )
    eng.portfolio = SimpleNamespace(_lots={"SMCI": lot})

    pos = Position(
        symbol="SMCI",
        qty=100,
        avg_entry_price=100.0,
        market_price=100.50,  # +0.25R profit (not yet 0.75R proof)
        stop_loss=98.0,
        trail_stop_dist=1.5,
    )

    # 1. During incubation (age < 5 min and peak_r 0.25R < 0.75R), stop MUST NOT ratchet!
    cand = eng._trail_candidate(pos, bar_high=100.80, bar_low=100.20)
    assert cand is None, "Trailing stop must not ratchet before achieving proof_r"

    # 2. Once price expands to +1.0R (market_price = 102.0), breakeven is armed (+0.15R = 100.30)
    pos.market_price = 102.0
    cand_proof = eng._trail_candidate(pos, bar_high=102.50, bar_low=101.80)
    assert cand_proof is not None
    # Breakeven floor is entry (100.0) + 0.15 * 2.0 = 100.30
    assert cand_proof >= 100.30, f"Expected cand >= 100.30, got {cand_proof}"


@pytest.mark.asyncio
async def test_cross_strategy_ticker_memory_derisks_reentry():
    """No-halt: a stock incurring a loss derisks across strategies, never blocks."""
    from app.core.domain import OrderSide, Position, Regime, Signal, SignalAction, utcnow
    from app.core.engine import TradingEngine
    from unittest.mock import AsyncMock, MagicMock

    eng = object.__new__(TradingEngine)
    eng._session_ticker_losses = {
        "MRNA": {
            "loss_count": 1,
            "last_loss_at": utcnow(),
            "total_loss": -208.0,
        }
    }
    eng.insights = MagicMock()
    eng.insights.on_signal = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng.pipeline = MagicMock()
    eng.risk = MagicMock()
    eng.clock = MagicMock(session_date=lambda now: "2026-09-23")
    eng._note_entry_results = MagicMock()
    eng.risk.config.symbol_quarantine_minutes = 60
    eng.risk.config.symbol_cooldown_minutes = 30
    eng.risk.config.max_correlated_entries_per_window = 2
    eng.risk.evaluate_entry = MagicMock(
        return_value=SimpleNamespace(approved=False, reason="test", order=None))
    eng._build_entry_ctx = AsyncMock(return_value=SimpleNamespace(equity=100_000.0))
    eng.gemini_council = None
    eng._recent_entries = []


    # Incoming signal from a DIFFERENT strategy (e.g. orb) with normal confidence (0.60)
    sig_low_conf = Signal(
        symbol="MRNA",
        action=SignalAction.ENTER_LONG,
        confidence=0.60,
        strategy="orb",
        reason="15m breakout",
        price=189.99,
    )
    eng.pipeline.process = MagicMock(return_value=([sig_low_conf], []))

    df_dummy = pd.DataFrame({"close": [189.99]})
    await eng._handle_entries("MRNA", [sig_low_conf], df_dummy, Regime.TREND_UP, utcnow())

    # Entry reaches risk sizing, derisked by failed-ticker memory.
    eng.risk.evaluate_entry.assert_called()
    assert sig_low_conf.dynamic_size_multiplier < 1.0

    # loss_count 2: high confidence also trades, derisked harder
    eng._session_ticker_losses["MRNA"]["loss_count"] = 2
    sig_high_conf = Signal(
        symbol="MRNA",
        action=SignalAction.ENTER_LONG,
        confidence=0.90,
        strategy="orb",
        reason="15m breakout",
        price=189.99,
    )
    eng.pipeline.process = MagicMock(return_value=([sig_high_conf], []))
    await eng._handle_entries("MRNA", [sig_high_conf], df_dummy, Regime.TREND_UP, utcnow())
    assert eng.risk.evaluate_entry.call_count == 2
    assert sig_high_conf.dynamic_size_multiplier <= 0.55


@pytest.mark.asyncio
async def test_scanner_blocks_otc_assets_in_discovery():
    """Verify _all_tradable_symbols strictly excludes OTC, Crypto, and non-major exchanges."""
    from app.core.scanner import MarketScanner

    scanner = object.__new__(MarketScanner)
    scanner._universe_cache = None
    scanner._tclient = MagicMock()

    class DummyAsset:
        def __init__(self, symbol, exchange, tradable=True, shortable=True):
            self.symbol = symbol
            self.exchange = exchange
            self.tradable = tradable
            self.shortable = shortable

    scanner._tclient.get_all_assets.return_value = [
        DummyAsset("AAPL", "NASDAQ"),
        DummyAsset("GME", "NYSE"),
        DummyAsset("SPY", "ARCA"),
        DummyAsset("BATS", "BATS"),
        DummyAsset("OTC_TRASH", "OTC"),
        DummyAsset("CRYPTO_DOGE", "CRYPTO"),
        DummyAsset("PINK_SHEET", ""),
    ]

    symbols = await scanner._all_tradable_symbols()
    assert "AAPL" in symbols
    assert "GME" in symbols
    assert "SPY" in symbols
    assert "BATS" in symbols
    assert "OTC_TRASH" not in symbols
    assert "CRYPTO_DOGE" not in symbols
    assert "PINK_SHEET" not in symbols


@pytest.mark.asyncio
async def test_scanner_stage1_filters_illiquid_and_flat_movers():
    """Verify _stage1 drops discovered live movers that have < $250k dollar vol or flat price action."""
    from app.core.scanner import MarketScanner

    scanner = object.__new__(MarketScanner)
    scanner.risk_config = None
    scanner.core_watchlist = []
    scanner.use_screener = True
    scanner.data = MagicMock()
    scanner._daily_cache = {}

    # 3 discovered live movers:
    # 1. ILLIQ: 10,000 shares * $5 = $50k volume (< $250k) -> must be rejected
    # 2. FLAT: 200,000 shares * $5 = $1M volume, but high == low (0% range) -> must be rejected
    # 3. MOVER: 100,000 shares * $5 = $500k volume, 5% range -> must be accepted
    scanner._fetch_alpaca_movers = AsyncMock(return_value=[
        {"symbol": "ILLIQ", "direction": "gainer", "change_pct": 10.0, "price": 5.0},
        {"symbol": "FLAT", "direction": "gainer", "change_pct": 5.0, "price": 5.0},
        {"symbol": "MOVER", "direction": "gainer", "change_pct": 12.0, "price": 5.0},
    ])

    dates = pd.date_range(end=datetime.now(UTC), periods=10, freq="D")

    df_illiq = pd.DataFrame({
        "open": [5.0] * 10, "high": [5.5] * 10, "low": [4.8] * 10, "close": [5.0] * 10,
        "volume": [10_000.0] * 10,
    }, index=dates)

    df_flat = pd.DataFrame({
        "open": [5.0] * 10, "high": [5.0] * 10, "low": [5.0] * 10, "close": [5.0] * 10,
        "volume": [200_000.0] * 10,
    }, index=dates)

    df_mover = pd.DataFrame({
        "open": [5.0] * 10, "high": [5.5] * 10, "low": [4.9] * 10, "close": [5.2] * 10,
        "volume": [2_000_000.0] * 10,  # clears unified avg dollar-volume bar (2026-12-11)
    }, index=dates)

    async def mock_history(sym, *args, **kwargs):
        if sym == "ILLIQ":
            return df_illiq
        if sym == "FLAT":
            return df_flat
        if sym == "MOVER":
            return df_mover
        return None

    scanner.data.history = AsyncMock(side_effect=mock_history)

    passed = await scanner._stage1(datetime.now(UTC))
    passed_symbols = [c["symbol"] for c in passed]

    assert "MOVER" in passed_symbols
    assert "ILLIQ" not in passed_symbols
    assert "FLAT" not in passed_symbols


# =============================================================================
# [ADDED 2026-10-12]: Regression test for MarketScanner screener cache initialization
# ORIGINAL INTENT: Guard against missing _screener_cache / _screener_cache_time attributes.
# REASON FOR CHANGE: Ensure MarketScanner.__init__ always initializes cache fields and
# _fetch_alpaca_movers doesn't raise AttributeError on uninitialized or fresh state.
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_market_scanner_initializes_cache_attributes():
    from app.core.scanner import MarketScanner

    mock_data = MagicMock()
    mock_data.provider = MagicMock()
    mock_data.provider._client = None

    scanner = MarketScanner(data_manager=mock_data, core_watchlist=["AAPL", "TSLA"])

    assert hasattr(scanner, "_screener_cache"), "MarketScanner missing _screener_cache attribute"
    assert hasattr(scanner, "_screener_cache_time"), "MarketScanner missing _screener_cache_time attribute"
    assert scanner._screener_cache is None
    assert scanner._screener_cache_time is None

    # Calling _fetch_alpaca_movers must not raise AttributeError
    res = await scanner._fetch_alpaca_movers(datetime.now(UTC))
    assert res == []
# =============================================================================



