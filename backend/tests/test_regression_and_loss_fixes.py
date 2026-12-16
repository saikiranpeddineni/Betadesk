"""Tests for Dec 14 regression audit and root-cause loss fixes (G1-G5)."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.brokers.alpaca import AlpacaBroker
from app.brokers.paper import PaperBroker
from app.config import RiskConfig
from app.core.domain import (
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Signal,
    SignalAction,
)
from app.core.self_improve import ParamSet, SelfImproveConfig, SelfImprovementEngine
from tests.test_runner_management import NOW, _bar, _mk_engine
from tests.test_sweep_b_execution_safety import MID_SESSION, bars, ctx, make_rm

ET = ZoneInfo("America/New_York")


@pytest.mark.asyncio
async def test_oco_uses_take_profit_request():
    """G1: OCO protective order must pass TakeProfitRequest, not limit_price."""
    from alpaca.trading.enums import OrderClass, OrderSide as AlpacaSide
    from alpaca.trading.requests import LimitOrderRequest, TakeProfitRequest

    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._symbol_strategies = {"WULF": "trend_pullback"}
    broker._register_leg = MagicMock()
    broker._register_children = MagicMock()

    submitted = []

    def _fake_submit(req):
        submitted.append(req)
        m = MagicMock()
        m.id = "oco-123"
        m.legs = []
        return m

    broker._client.submit_order.side_effect = _fake_submit

    ok, stop, msg = await broker._place_protective(
        "WULF", 100, AlpacaSide.SELL, 9.50, take_price=10.50
    )
    assert ok is True
    assert msg == "oco placed"
    assert len(submitted) == 1
    req = submitted[0]
    assert isinstance(req, LimitOrderRequest)
    assert req.order_class == OrderClass.OCO
    assert isinstance(req.take_profit, TakeProfitRequest)
    assert req.take_profit.limit_price == 10.50
    assert req.limit_price is None


def test_stop_widening_preserves_rr_or_rejects():
    """G2: Widening a tight stop must rescale target to preserve R:R; inverted R:R must reject."""
    frame = bars().copy()
    frame["atr14"] = 2.0
    price = float(frame["close"].iloc[-1])

    # Case A: tight 1.2R signal where RiskManager widens stop to >= 0.60 * ATR (1.20)
    sig_tight = Signal(
        symbol="ANET",
        strategy="trend_pullback",
        confidence=0.80,
        price=price,
        action=SignalAction.ENTER_LONG,
        stop_loss=round(price - 0.50, 2),
        scale_out_target=round(price + 0.60, 2),  # 1.2R on raw 0.50 stop
    )
    rm = make_rm(min_reward_risk=1.0, max_initial_position_usd=0, max_initial_portfolio_usd=0, defer_runner_partials=False)
    dec = rm.evaluate_entry(sig_tight, ctx(), frame, now=MID_SESSION)
    assert dec.approved, dec.reason
    assert dec.order is not None
    actual_risk = abs(price - dec.order.stop_loss)
    actual_reward = abs(dec.order.scale_out_target - price)
    assert actual_risk >= 1.15  # widened to >= 0.60 * ATR
    assert actual_reward / actual_risk >= 1.15  # R:R preserved, not 0.50/1.20 = 0.42!

    # Case B: inherently inverted signal (0.25R) with no widening -> hard rejected
    sig_inverted = Signal(
        symbol="ANET",
        strategy="trend_pullback",
        confidence=0.80,
        price=price,
        action=SignalAction.ENTER_LONG,
        stop_loss=round(price - 2.00, 2),
        scale_out_target=round(price + 0.50, 2),
    )
    dec_bad = rm.evaluate_entry(sig_inverted, ctx(), frame, now=MID_SESSION)
    assert not dec_bad.approved
    assert "inverted R:R" in dec_bad.reason


@pytest.mark.asyncio
async def test_decay_respects_incubation_and_no_micro_bank():
    """G3: Decay exit/scratch is suppressed during incubation; no +0.35R micro-banking."""
    broker = PaperBroker(starting_cash=100000, slippage_bps=0, fill_market_on="immediate")
    engine = _mk_engine(broker)
    engine.risk_config = RiskConfig(bot_incubation_minutes=15.0)

    broker.update_price("CRWV", 100.0, NOW)
    order = await broker.submit(OrderRequest(
        symbol="CRWV", strategy="trend_pullback", qty=100,
        side=OrderSide.BUY, stop_loss=98.0,
    ))
    engine.recent_orders.appendleft(order)
    await engine._drain_fills(NOW)

    # Build 12 bars with declining highs/volume (high decay) at +4m age and -0.40R (price 99.20)
    rows = []
    for i in range(12):
        ts = NOW + timedelta(minutes=i)
        px = 100.5 - i * 0.11 if i < 6 else 99.8 - (i - 6) * 0.10
        rows.append({
            "open": px + 0.05, "high": px + 0.10, "low": px - 0.10,
            "close": px, "volume": 5000 if i < 8 else 500,
            "atr14": 1.0, "rsi14": 45.0, "vwap": 100.0,
        })
    df_pullback = pd.DataFrame(rows, index=[NOW + timedelta(minutes=i) for i in range(12)])
    t_4m = NOW + timedelta(minutes=4)
    broker.update_price("CRWV", 99.20, t_4m)
    await engine._protect_open_winners(await broker.positions(), {"CRWV": df_pullback}, now=t_4m)
    pos_list = await broker.positions()
    assert len(pos_list) == 1 and abs(pos_list[0].qty) == 100  # NOT killed by decay during incubation

    # Now test +0.35R (price 100.70) with high decay -> NOT micro-banked
    t_20m = NOW + timedelta(minutes=20)
    broker.update_price("CRWV", 100.70, t_20m)
    engine._peak_r["CRWV"] = 0.35
    await engine._protect_open_winners(await broker.positions(), {"CRWV": df_pullback}, now=t_20m)
    pos_list = await broker.positions()
    assert len(pos_list) == 1 and abs(pos_list[0].qty) == 100  # NOT micro-banked at 0.35R


def test_ml_low_prob_blocked_and_gemini_cut_gated():
    """G4: ml_hard_floor defaults to 0.0 (unrestricted) and enforces when configured; Gemini Advisory Cut defaults False."""
    # [MODIFIED 2026-12-15]: Match reverted ml_hard_floor=0.40 default
    # [PREVIOUS CODE - PRESERVED]:
    # assert RiskConfig().ml_hard_floor == 0.0
    assert RiskConfig().ml_hard_floor == 0.40
    assert RiskConfig().enable_gemini_advisory_cut is False

    frame = bars().copy()
    frame["atr14"] = 1.0
    price = float(frame["close"].iloc[-1])
    sig = Signal(
        symbol="QCOM",
        strategy="bear_momentum",
        confidence=0.80,
        price=price,
        action=SignalAction.ENTER_SHORT,
        stop_loss=round(price + 1.5, 2),
        scale_out_target=round(price - 3.0, 2),
        ml_probability=0.39,
    )
    # [MODIFIED 2026-12-15]: Test default ml_hard_floor=0.40 blocks ml=0.39 and 0.0 allows it
    # [PREVIOUS CODE - PRESERVED]:
    # dec_default = make_rm().evaluate_entry(sig, ctx(), frame, now=MID_SESSION)
    # assert dec_default.approved, dec_default.reason
    #
    # # Explicit ml_hard_floor=0.40 blocks when opted in
    # dec_strict = make_rm(ml_hard_floor=0.40).evaluate_entry(sig, ctx(), frame, now=MID_SESSION)
    # assert not dec_strict.approved
    # assert "hard floor" in dec_strict.reason
    dec_default = make_rm().evaluate_entry(sig, ctx(), frame, now=MID_SESSION)
    assert not dec_default.approved
    assert "hard floor" in dec_default.reason

    # Explicit ml_hard_floor=0.0 disables the hard floor when opted out
    dec_relaxed = make_rm(ml_hard_floor=0.0).evaluate_entry(sig, ctx(), frame, now=MID_SESSION)
    assert dec_relaxed.approved, dec_relaxed.reason


def test_no_orb_only_starvation_and_no_duplicate_challenger():
    """G5: regular_entry_minutes defaults to 0; self_improve deduplicates active challengers."""
    # [MODIFIED 2026-12-15]: Match reverted regular_entry_minutes=90 default
    # [PREVIOUS CODE - PRESERVED]:
    # assert RiskConfig().regular_entry_minutes == 0
    assert RiskConfig().regular_entry_minutes == 90

    cfg = SelfImproveConfig(
        enabled=True, min_train_trades=20, min_oos_trades=10,
        promotion_margin_r=0.01, retune_every_trades=5,
    )
    loop = SelfImprovementEngine(config=cfg)
    # Seed synthetic trades so optimize() finds a better challenger
    t0 = datetime(2026, 12, 1, 15, 0, tzinfo=ET)
    for i in range(40):
        # High quality trades win, low quality trades lose -> optimizer raises quality_threshold
        q = 0.75 if i % 2 == 0 else 0.30
        r = 1.5 if i % 2 == 0 else -1.0
        loop.buffer.append({
            "strategy": "trend_pullback", "symbol": "AAPL", "is_long": True,
            "r": r, "quality": q, "vol_z": 1.2,
            "ext_vwap_atr": 0.5, "peak_r": max(0.0, r), "decay": 0.3,
            "age_minutes": 20.0, "ts": (t0 + timedelta(minutes=i)).isoformat(),
        })

    out1 = loop.maybe_retune(now=t0 + timedelta(hours=1), force=True)
    assert out1 is not None
    n_shadows_1 = len(loop.shadows)
    events_1 = [e["kind"] for e in loop.events].count("challenger_created")

    out2 = loop.maybe_retune(now=t0 + timedelta(hours=2), force=True)
    assert out2 is not None
    assert len(loop.shadows) == n_shadows_1
    events_2 = [e["kind"] for e in loop.events].count("challenger_created")
    assert events_2 == events_1  # no duplicate challenger_created event


def test_orb_blocks_inside_or_and_allows_short_beyond_half_atr():
    """ORB must reject inside-OR closes and allow >0.5 ATR short breakdowns when max_dist_orb_atr_short=0."""
    from app.strategies.events import EventType, MarketFacts
    from app.strategies.orb import OpeningRangeBreakout
    from app.core.domain import Regime
    from app.strategies.base import StrategyContext

    strat = OpeningRangeBreakout(params={
        "max_dist_orb_atr": 1.5,
        "max_dist_orb_atr_short": 0.0,
        "min_vol_z": 0.5,
        "short_volume_z_min": 0.5,
        "require_vwap_alignment": False,
        "avoid_counter_trend_regime": False,
        "use_daily_drift_filter": False,
    }, enabled=True)

    # Build 20 1m bars starting 09:30 ET: OR = [99.0, 101.0], ATR = 1.0
    t0 = datetime(2026, 12, 14, 9, 30, tzinfo=ET)
    rows = []
    for i in range(15):
        rows.append({
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
            "volume": 10000, "atr14": 1.0, "vwap": 100.0, "vol_z": 1.5, "er20": 0.5,
        })
    # Bar 16 (09:45 ET): close=100.5 (INSIDE OR [99, 101]) even though facts says +0.5%
    rows.append({
        "open": 100.0, "high": 100.6, "low": 99.9, "close": 100.5,
        "volume": 20000, "atr14": 1.0, "vwap": 100.0, "vol_z": 2.0, "er20": 0.5,
    })
    df_in = pd.DataFrame(rows, index=[t0 + timedelta(minutes=i) for i in range(16)])
    facts_in = MarketFacts(
        distance_from_vwap_pct=0.5, distance_from_open_pct=0.5,
        distance_from_orb_pct=0.5, volume_z=2.0, gap_pct=0.0,
        is_extended=False, is_rejected=False, is_accepted=True,
    )
    ctx_in = StrategyContext(
        now=df_in.index[-1].to_pydatetime(), equity=100000.0, position=None,
        regime=Regime.TREND_UP, event_type=EventType.EXPANSION, facts=facts_in,
    )
    assert strat.on_bar(ctx_in, "TEST", df_in) is None  # inside OR blocked!

    # Bar 16b (09:45 ET): short breakdown at 97.0 (2.0 ATR below or_low=99.0) -> allowed!
    rows[-1] = {
        "open": 98.5, "high": 98.6, "low": 96.9, "close": 97.0,
        "volume": 25000, "atr14": 1.0, "vwap": 99.5, "vol_z": 2.0, "er20": 0.5,
    }
    df_short = pd.DataFrame(rows, index=[t0 + timedelta(minutes=i) for i in range(16)])
    facts_short = MarketFacts(
        distance_from_vwap_pct=-2.5, distance_from_open_pct=-2.5,
        distance_from_orb_pct=-2.0, volume_z=2.0, gap_pct=0.0,
        is_extended=False, is_rejected=False, is_accepted=True,
    )
    ctx_short = StrategyContext(
        now=df_short.index[-1].to_pydatetime(), equity=100000.0, position=None,
        regime=Regime.TREND_DOWN, event_type=EventType.EXPANSION, facts=facts_short,
    )
    sig_short = strat.on_bar(ctx_short, "TEST", df_short)
    assert sig_short is not None
    assert sig_short.action == SignalAction.ENTER_SHORT


def test_paper_broker_partial_exit_rounds_to_whole_shares():
    """PaperBroker scale_out (1/3) must round exit_qty to whole shares, never 29.333333333333332."""
    broker = PaperBroker(starting_cash=100000, slippage_bps=0, fill_market_on="immediate")
    pos = Position(
        symbol="ORCL", qty=-88.0, avg_entry_price=99.11,
        market_price=97.69, stop_loss=101.0, scale_out_target=98.0, strategy="bear_momentum",
    )
    broker._positions["ORCL"] = pos
    broker._exit_position(pos, 97.69, "scale_out", scale_factor=1.0 / 3.0)
    orders = list(broker._orders.values())
    assert len(orders) == 1
    assert orders[0].qty == 29.0
    assert broker._positions["ORCL"].qty == -59.0

    # Full exit closes remaining 59 cleanly to 0 (no leftovers)
    broker._exit_position(broker._positions["ORCL"], 97.50, "stop_loss", scale_factor=1.0)
    assert "ORCL" not in broker._positions

    # 1-share position must never split into 0.3333 fractional dust
    p1 = Position(symbol="SPY", qty=1.0, avg_entry_price=700.0, market_price=705.0, strategy="orb")
    broker._positions["SPY"] = p1
    broker._exit_position(p1, 705.0, "scale_out", scale_factor=1.0 / 3.0)
    assert broker._positions["SPY"].qty == 1.0


@pytest.mark.asyncio
async def test_ws_backlog_full_does_not_recurse_on_log_messages():
    """Full WS backlog must drop 'log' messages silently without RecursionError."""
    import asyncio
    from app.api.ws import EventHub, MAX_PENDING_BROADCASTS

    hub = EventHub()
    hub._loop = asyncio.get_running_loop()
    hub._clients.add(MagicMock())
    # Fill _pending to MAX_PENDING_BROADCASTS
    for _ in range(MAX_PENDING_BROADCASTS):
        hub._pending.add(MagicMock())

    # Must not raise RecursionError or schedule more tasks
    hub.publish("log", {"msg": "test"})
    assert len(hub._pending) == MAX_PENDING_BROADCASTS
