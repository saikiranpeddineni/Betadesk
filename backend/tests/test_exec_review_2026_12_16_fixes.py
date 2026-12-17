import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiDecision, derisk_floor
from app.brokers.alpaca import AlpacaBroker
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderRequest, OrderSide, OrderType, Regime, Signal, SignalAction
from app.core.engine import TradingEngine
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.events import EventType
from app.strategies.reversal import VwapReversion


def _make_reversal_df(close_px: float, vwap_px: float, atr_px: float = 1.0) -> pd.DataFrame:
    idx = pd.date_range("2026-12-15 15:00", periods=70, freq="1min", tz=timezone.utc)
    df = pd.DataFrame(
        {
            "open": np.full(70, close_px),
            "high": np.full(70, close_px + 0.3),
            "low": np.full(70, close_px - 0.3),
            "close": np.full(70, close_px),
            "volume": np.full(70, 50000.0),
            "atr": np.full(70, atr_px),
            "atr14": np.full(70, atr_px),
            "vwap": np.full(70, vwap_px),
            "vwap_dist_pct": np.full(70, (close_px - vwap_px) / vwap_px * 100.0),
            "rsi2": np.full(70, 8.0),
            "er20": np.full(70, 0.15),
        },
        index=idx,
    )
    df.loc[df.index[-2], "low"] = close_px - 0.6
    df.loc[df.index[-1], "open"] = close_px - 0.1
    df.loc[df.index[-1], "low"] = close_px - 0.5
    df.loc[df.index[-1], "high"] = close_px + 0.1
    df.loc[df.index[-1], "close"] = close_px
    return df


def test_p0_1_deferred_runner_promotes_at_5r_and_targets_10r():
    src = Path("backend/app/core/engine.py").read_text(encoding="utf-8")
    # Unconditional 5R close must be commented out; 10R target active
    active_lines = [ln.strip() for ln in src.splitlines() if not ln.strip().startswith("#")]
    active_code = "\n".join(active_lines)
    assert 'reason="Runner at 5R"' not in active_code
    assert 'reason="Runner at 10R"' in active_code
    assert "_bank_target_r[sym] = max(self._bank_target_r.get(sym, 1.0), 10.0)" in active_code


def test_p0_2_initial_risk_caps_250_1800_enforced():
    cfg = RiskConfig(
        risk_per_trade_pct=1.0,
        max_dollar_risk=500.0,
        max_initial_position_usd=250.0,
        max_initial_portfolio_usd=1800.0,
    )
    rm = RiskManager(cfg, MarketClock())
    df = _make_reversal_df(close_px=100.0, vwap_px=103.0, atr_px=1.0)
    sig = Signal(
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="test",
        price=100.0,
        stop_loss=99.0,
        take_profit=103.0,
    )
    ctx = AccountContext(
        equity=100_000.0,
        cash=100_000.0,
        buying_power=200_000.0,
        positions=[],
        day_pnl=0.0,
        peak_equity=100_000.0,
        session_start_equity=100_000.0,
        session_peak_equity=100_000.0,
        day_trades_today=0,
    )
    dec = rm.evaluate_entry(sig, ctx, df, now=df.index[-1].to_pydatetime())
    assert dec.approved and dec.order is not None
    assert dec.order.fixed_stop_budget is True
    worst_risk = dec.order.qty * abs(dec.order.limit_price - dec.order.stop_loss)
    assert worst_risk <= 250.0


@pytest.mark.asyncio
async def test_p0_3_alpaca_pending_orders_preserve_leg_stops():
    broker = AlpacaBroker.__new__(AlpacaBroker)
    broker._meta = {}
    broker._order_parent_ids = {}
    broker._order_leg = {}
    broker._symbol_strategies = {}

    stop_leg = SimpleNamespace(id="leg_s", type="stop", stop_price="98.50", limit_price=None)
    tp_leg = SimpleNamespace(id="leg_t", type="limit", stop_price=None, limit_price="104.00")
    parent = SimpleNamespace(
        id="ord_1",
        client_order_id="s_orb_1",
        symbol="AAPL",
        side="buy",
        qty="100",
        type="limit",
        limit_price="100.00",
        status="new",
        filled_qty="0",
        filled_avg_price=None,
        submitted_at=datetime.now(timezone.utc),
        filled_at=None,
        legs=[stop_leg, tp_leg],
    )
    client = MagicMock()
    client.get_orders.return_value = [parent]
    broker._client = client

    orders = await broker.open_orders()
    assert len(orders) == 1
    assert orders[0].stop_loss == pytest.approx(98.50)
    assert orders[0].take_profit == pytest.approx(104.00)


@pytest.mark.asyncio
async def test_p0_3_alpaca_retry_stop_widening_rescales_qty():
    broker = AlpacaBroker.__new__(AlpacaBroker)
    broker._meta = {}
    broker._order_parent_ids = {}
    broker._order_leg = {}
    broker._symbol_strategies = {}

    submitted_requests = []

    def _submit_order(req_obj):
        submitted_requests.append(req_obj)
        if len(submitted_requests) == 1:
            raise Exception('{"base_price":"100.00","code":42210000,"message":"stop_loss.stop_price must be <= base_price - 0.01"}')
        return SimpleNamespace(
            id="ord_retry",
            client_order_id="c1",
            symbol="AAPL",
            side="buy",
            qty=str(req_obj.qty),
            type="limit",
            limit_price="100.15",
            status="new",
            filled_qty="0",
            filled_avg_price=None,
            submitted_at=datetime.now(timezone.utc),
            filled_at=None,
        )

    client = MagicMock()
    client.submit_order.side_effect = _submit_order
    broker._client = client

    req = OrderRequest(
        symbol="AAPL",
        side=OrderSide.BUY,
        qty=100,  # 100 * $0.50 = $50 intended risk
        order_type=OrderType.LIMIT,
        limit_price=100.00,
        stop_loss=99.50,
        fixed_stop_budget=False,
        strategy="orb",
        reason="test",
    )
    # Note: on retry, base_price=100.00, ref_price=100.00, intended_risk=0.50 -> new_stop=99.50 (no widening)
    # Force a tighter initial stop so base_price=100.00 vs limit_price=100.50 widens stop from 0.50 to 1.00
    req.limit_price = 100.50
    req.stop_loss = 100.00  # intended_risk = 0.50 ($50 risk), but base_price=100.00 pushes new_stop to 99.50 (1.00 risk from 100.50)
    await broker.submit(req)
    assert len(submitted_requests) == 2
    retry_req = submitted_requests[1]
    assert int(retry_req.qty) <= 50  # rescaled from 100 -> 50 to preserve $50 risk


def test_p1_three_category_partial_deferral():
    cfg = RiskConfig(defer_runner_partials=True, keep_trend_partials=True)
    # Exceptional runners defer
    for s in ("orb", "gap_and_go", "bear_momentum", "news_breakout"):
        assert cfg.defer_partials(s) is True
    # Ordinary continuation & mean reversion do not defer when keep_trend_partials=True
    for s in ("trend_pullback", "momentum", "relative_strength", "bb_squeeze", "vwap_reversion", "rsi2_reversion"):
        assert cfg.defer_partials(s) is False


def test_p1_structured_council_rejected_field():
    rej = derisk_floor(GeminiDecision("REJECTED", 0.9, "HIGH", "Custom text without brackets", 0.0))
    assert rej.verdict == "DERISK"
    assert rej.council_rejected is True

    der = derisk_floor(GeminiDecision("DERISK", 0.7, "MEDIUM", "Size down", 0.5))
    assert der.council_rejected is False

    app = derisk_floor(GeminiDecision("APPROVED", 0.85, "LOW", "Good", 1.0))
    assert app.council_rejected is False


def test_p1_vwap_reversion_requires_net_cost_buffer():
    strat = VwapReversion(params={"allow_trend_regime": False})
    # Price 98.99 vs VWAP 100.00 -> reward = 1.01, stop = 1.00, cost_buffer = 0.148 -> 1.01 < 1.148 -> blocked
    df_marginal = _make_reversal_df(close_px=98.99, vwap_px=100.0, atr_px=1.0)
    ctx = StrategyContext(
        position=None,
        equity=100_000.0,
        regime=Regime.RANGE,
        now=df_marginal.index[-1].to_pydatetime(),
        event_type=EventType.REVERSAL,
        facts=None,
    )
    assert strat.on_bar(ctx, "NET", df_marginal) is None

    # Price 97.00 vs VWAP 100.00 -> reward = 3.00 >> 1.00 + 0.145 -> allowed
    df_good = _make_reversal_df(close_px=97.00, vwap_px=100.0, atr_px=1.0)
    assert strat.on_bar(ctx, "NET", df_good) is not None


@pytest.mark.asyncio
async def test_p0_1_behavioral_5r_promotion_to_10r_ratchet_and_exit():
    from datetime import timedelta
    from app.brokers.paper import PaperBroker
    from tests.test_bounded_runner import _bar, _mk_engine

    now = datetime(2026, 12, 16, 15, 30, tzinfo=timezone.utc)
    broker = PaperBroker(starting_cash=100_000.0, slippage_bps=0.0, fill_market_on="immediate")
    engine = _mk_engine(broker)
    engine.risk_config = RiskConfig(defer_runner_partials=True, enable_anti_panic_mode=True)
    broker.update_price("T", 100.0, now)
    order = await broker.submit(OrderRequest(
        symbol="T", strategy="orb", qty=10, side=OrderSide.BUY, stop_loss=98.0,
    ))
    engine.recent_orders.appendleft(order)
    await engine._drain_fills(now)

    # 5.1R -> promotes to 10R runner, does NOT close
    t1 = now + timedelta(minutes=1)
    broker.update_price("T", 110.2, t1)
    await engine._protect_open_winners(await broker.positions(), {"T": pd.DataFrame([_bar(110.2, 110.2, 110.0, 110.2)], index=[t1])}, now=t1)
    assert len(await broker.positions()) == 1
    assert engine._bank_target_r["T"] == pytest.approx(10.0)

    # 6.5R (113.0) -> 75% tier locks >= 4.875R (stop >= 109.75)
    t2 = now + timedelta(minutes=2)
    broker.update_price("T", 113.0, t2)
    await engine._protect_open_winners(await broker.positions(), {"T": pd.DataFrame([_bar(113.0, 113.0, 112.5, 113.0)], index=[t2])}, now=t2)
    pos2 = (await broker.positions())[0]
    assert pos2.stop_loss >= 109.75

    # 8.5R (117.0) -> 80% tier locks >= 6.8R (stop >= 113.60)
    t3 = now + timedelta(minutes=3)
    broker.update_price("T", 117.0, t3)
    await engine._protect_open_winners(await broker.positions(), {"T": pd.DataFrame([_bar(117.0, 117.0, 116.5, 117.0)], index=[t3])}, now=t3)
    pos3 = (await broker.positions())[0]
    assert pos3.stop_loss >= 113.60

    # 10.1R (120.2) -> closes at 10R target
    t4 = now + timedelta(minutes=4)
    broker.update_price("T", 120.2, t4)
    await engine._protect_open_winners(await broker.positions(), {"T": pd.DataFrame([_bar(120.2, 120.2, 120.0, 120.2)], index=[t4])}, now=t4)
    assert not await broker.positions()
    assert engine.portfolio.trades[0].r_multiple == pytest.approx(10.1)


@pytest.mark.asyncio
async def test_p0_3_alpaca_retry_aborts_when_zero_shares_affordable():
    broker = AlpacaBroker.__new__(AlpacaBroker)
    broker._meta = {}
    broker._order_parent_ids = {}
    broker._order_leg = {}
    broker._symbol_strategies = {}

    client = MagicMock()
    # $5 approved risk (10 sh * $0.50), but base_price=92.50 vs limit=100.50 -> new_risk=$8.00/sh -> 0 shares affordable
    client.submit_order.side_effect = Exception(
        '{"base_price":"92.50","code":42210000,"message":"stop_loss.stop_price must be <= base_price - 0.01"}'
    )
    broker._client = client

    req = OrderRequest(
        symbol="AAPL", side=OrderSide.BUY, qty=10,
        order_type=OrderType.LIMIT, limit_price=100.50, stop_loss=100.00,
        fixed_stop_budget=False, strategy="orb", reason="test",
    )
    res = await broker.submit(req)
    assert res.status.value == "rejected"
    assert client.submit_order.call_count == 1  # Aborted before submitting >$5 risk retry


@pytest.mark.asyncio
async def test_p0_3_alpaca_layer2_retry_rescales_qty():
    broker = AlpacaBroker.__new__(AlpacaBroker)
    broker._meta = {}
    broker._order_parent_ids = {}
    broker._order_leg = {}
    broker._symbol_strategies = {}

    submitted_requests = []

    def _submit_order(req_obj):
        submitted_requests.append(req_obj)
        if len(submitted_requests) == 1:
            raise Exception('{"base_price":"100.00","code":42210000,"message":"stop_loss.stop_price must be <= base_price - 0.01"}')
        if len(submitted_requests) == 2:
            raise Exception('{"base_price":"99.00","code":42210000,"message":"stop_loss.stop_price must be <= base_price - 0.01"}')
        return SimpleNamespace(
            id="ord_l2", client_order_id="c2", symbol="AAPL", side="buy",
            qty=str(req_obj.qty), type="limit", limit_price="100.50",
            status="new", filled_qty="0", filled_avg_price=None,
            submitted_at=datetime.now(timezone.utc), filled_at=None,
        )

    client = MagicMock()
    client.submit_order.side_effect = _submit_order
    broker._client = client

    req = OrderRequest(
        symbol="AAPL", side=OrderSide.BUY, qty=100,  # 100 * $0.50 = $50 intended risk
        order_type=OrderType.LIMIT, limit_price=100.50, stop_loss=100.00,
        fixed_stop_budget=False, strategy="orb", reason="test",
    )
    res = await broker.submit(req)
    assert res.id == "ord_l2"
    assert len(submitted_requests) == 3
    # Layer 2 base=99.00 -> r_stop=98.50 -> new_risk=2.00/sh -> qty rescaled to <= 25 ($50 / $2.00)
    assert int(submitted_requests[2].qty) <= 25


def test_p0_4_benchmark_episode_risk_and_persistence_order():
    import sys
    sys.path.insert(0, "scripts")
    import run_standard_3_backtests as bmod

    # 3 partial exit legs of one $250-risk episode
    trades = [
        SimpleNamespace(symbol="AAPL", entry_at="2026-12-15T15:00:00", strategy="orb", qty=40, initial_risk_per_share=2.0),
        SimpleNamespace(symbol="AAPL", entry_at="2026-12-15T15:00:00", strategy="orb", qty=40, initial_risk_per_share=2.0),
        SimpleNamespace(symbol="AAPL", entry_at="2026-12-15T15:00:00", strategy="orb", qty=45, initial_risk_per_share=2.0),
    ]
    res = SimpleNamespace(trades=trades)
    meta = bmod.build_reproducibility_metadata(
        res=res,
        risk_config=RiskConfig(),
        strategies_dict={"orb": {"enabled": True, "params": {}}},
        model=SimpleNamespace(version="v-test"),
        params=SimpleNamespace(slippage_bps=5.0, commission_per_share=0.0035),
    )
    assert meta["episode_count"] == 1
    assert meta["actual_avg_episode_initial_risk_usd"] == pytest.approx(250.0)
    assert "git_dirty" in meta
    assert "orb" in meta["effective_strategy_params"]

    src = Path("scripts/run_standard_3_backtests.py").read_text(encoding="utf-8")
    assert src.index("build_reproducibility_metadata(") < src.index("db.save_backtest(")


def test_degraded_gemini_fallback_derisks_without_hard_reject():
    from app.ai.gemini_agent import GeminiAgentCouncil

    council = GeminiAgentCouncil(api_key="", enabled=True)
    df = _make_reversal_df(close_px=100.0, vwap_px=101.0, atr_px=1.0)
    df["vol_z"] = -0.2
    sig = Signal(
        symbol="AMD",
        action=SignalAction.ENTER_SHORT,
        confidence=0.75,
        strategy="orb",
        reason="ORB breakdown",
        price=100.0,
        stop_loss=101.5,
        take_profit=96.0,
    )
    dec = council._deterministic_evaluate_entry(sig, "AMD", df, degraded=True)
    assert dec.verdict == "DERISK"
    assert dec.council_rejected is False
