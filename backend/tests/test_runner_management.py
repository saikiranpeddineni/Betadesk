"""Runner-protection regression tests: bank half, never give the rest back."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from app.brokers.paper import PaperBroker
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderRequest, OrderSide, OrderType, Position, SignalAction
from app.core.engine import TradingEngine
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import RiskManager
from app.strategies.base import StrategyContext
from app.strategies.orb import OpeningRangeBreakout

NOW = datetime(2026, 1, 6, 15, 30, tzinfo=UTC)


def _bar(o, h, l, c, v=1000.0):
    return pd.Series({"open": o, "high": h, "low": l, "close": c, "volume": v})


class _Db:
    def save_trade(self, *a, **k): ...
    def save_order(self, *a, **k): ...


def _mk_engine(broker: PaperBroker) -> TradingEngine:
    eng = object.__new__(TradingEngine)
    eng.broker = broker
    eng.portfolio = PortfolioTracker()
    eng.risk = RiskManager(RiskConfig(), MarketClock(always_open=True))
    eng.db = _Db()
    eng.publish = lambda *_a, **_k: None
    eng.insights = SimpleNamespace(
        on_performance=lambda stats, day_pnl: SimpleNamespace(model_dump=lambda mode=None: {})
    )
    eng.mode = "paper"
    eng.recent_orders = deque()
    eng._trail_water = {}
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._bank_target_r = {}
    eng._last_harvest_eval_r = {}
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._last_exits = {}
    eng._trades_since_insight = 0
    return eng


def test_paper_update_stop_loss_is_favorable_only():
    async def run():
        b = PaperBroker(starting_cash=10_000, fill_market_on="immediate")
        b.update_price("T", 100.0, NOW)
        await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=10,
                                    order_type=OrderType.MARKET, stop_loss=98))
        pos = (await b.positions())[0]
        assert pos.stop_loss == 98
        assert (await b.update_stop_loss("T", 99)).ok
        b.update_price("T", 102.0, NOW)  # stop must not be through market
        assert (await b.update_stop_loss("T", 101)).ok
        assert (await b.update_stop_loss("T", 100)).status.value == "already_better"  # downgrade refused, still hedged
        assert pos.stop_loss == 101

        b.update_price("S", 100.0, NOW)
        await b.submit(OrderRequest(symbol="S", side=OrderSide.SELL, qty=10,
                                    order_type=OrderType.MARKET, stop_loss=102))
        b.update_price("S", 98.0, NOW)
        assert (await b.update_stop_loss("S", 101)).ok
        assert (await b.update_stop_loss("S", 103)).status.value == "already_better"
        return True

    assert asyncio.run(run())


def test_breakeven_protects_runner_after_scale_out():
    async def run():
        b = PaperBroker(starting_cash=10_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("T", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=4,
                                            order_type=OrderType.MARKET,
                                            stop_loss=98, reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)
        lot = eng.portfolio._lots["T"]
        assert lot.initial_risk_per_share == pytest.approx(2.0)

        b.process_bar("T", _bar(103, 104, 102, 103), t0 + timedelta(minutes=1))

        scale = await b.submit(OrderRequest(symbol="T", side=OrderSide.SELL, qty=2,
                                            order_type=OrderType.MARKET,
                                            reason="Scaled out 50% at 2R"))
        eng.recent_orders.appendleft(scale)
        await eng._drain_fills(t0 + timedelta(minutes=1))

        pos = (await b.positions())[0]
        assert pos.qty == 2
        assert pos.stop_loss == pytest.approx(100.0), "runner stop must be at breakeven"
        assert pos.trail_stop_dist is None, "no auto-trail: runners keep unlimited upside"

        # Adverse reversal back through entry: runner exits AT entry, not at 98.
        b.process_bar("T", _bar(100.5, 100.6, 99.7, 99.9), t0 + timedelta(minutes=2))
        await eng._drain_fills(t0 + timedelta(minutes=2))
        assert not (await b.positions())
        # half: +3/share x2 = +6 ; runner: entry(100) -> BE exit(100) = 0
        # Old behaviour (stop left at 98): runner would have been -4 => net +2.
        assert eng.portfolio.realized_pnl == pytest.approx(6.0, abs=0.01)
        assert eng.portfolio.trades[-1].pnl == pytest.approx(0.0)
        return True

    assert asyncio.run(run())


def test_runner_survives_pullback_and_keeps_upside(monkeypatch):
    """Ladder: a +4.5R spike locks the floor near the peak instead of round-tripping."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    async def run():
        b = PaperBroker(starting_cash=10_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("T", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=4,
                                            order_type=OrderType.MARKET,
                                            stop_loss=98, reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        b.process_bar("T", _bar(103, 104, 102, 103), t0 + timedelta(minutes=1))
        scale = await b.submit(OrderRequest(symbol="T", side=OrderSide.SELL, qty=2,
                                            order_type=OrderType.MARKET,
                                            reason="Scaled out 50% at 2R"))
        eng.recent_orders.appendleft(scale)
        await eng._drain_fills(t0 + timedelta(minutes=1))
        assert (await b.positions())[0].stop_loss == pytest.approx(100.0)

        # Spike to +4.5R: ladder must ratchet the floor to max(peak - buffer, 80% of peak).
        big = _bar(108, 109, 107, 108)
        b.process_bar("T", big, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([big])})
        pos = (await b.positions())[0]
        # [MODIFIED 2026-12-17]: At 4.5R peak (risk=2), 75% tier locks 3.375R -> 106.75
        # [PREVIOUS CODE - PRESERVED]:
        # assert pos.stop_loss == pytest.approx(106.0), "partial banked -> extended-runner buffer floor"
        # [NEW CODE]:
        assert pos.stop_loss == pytest.approx(106.75), "partial banked -> extended-runner progressive floor"

        # Routine pullback to the locked floor banks profit instead of giving back.
        b.process_bar("T", _bar(107.5, 107.6, 105.8, 106.9), t0 + timedelta(minutes=3))
        await eng._drain_fills(t0 + timedelta(minutes=3))
        assert not (await b.positions())
        # scale-out +6 (2 @ +3), runner +14.4 (2 @ entry100 -> ladder exit 107.2)
        # [MODIFIED 2026-12-17]: scale +6, runner 2 @ 106.75 floor (+13.50) = 19.50
        # [PREVIOUS CODE - PRESERVED]:
        # assert eng.portfolio.realized_pnl == pytest.approx(18.0, abs=0.01)  # scale +6, runner 2 @ 106 floor
        # [NEW CODE]:
        assert eng.portfolio.realized_pnl == pytest.approx(19.50, abs=0.01)  # scale +6, runner 2 @ 106.75 floor
        return True

    assert asyncio.run(run())


def test_ladder_never_arms_below_2r_and_never_loosens(monkeypatch):
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    async def run():
        b = PaperBroker(starting_cash=10_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("T", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=4,
                                            order_type=OrderType.MARKET,
                                            stop_loss=98, reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # +1.5R wick: below arm point -> only breakeven lock, no ladder floor
        bar15 = _bar(102.8, 103.0, 101.5, 101.6)
        b.process_bar("T", bar15, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([bar15])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(100.0)

        # +3R peak -> floor at max(3R - 1R buffer, 3R * 0.80) = +2.4R; then a weaker
        # high must NOT lower it.
        bar30 = _bar(105, 106, 104, 105)
        b.process_bar("T", bar30, t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([bar30])})
        assert pos.stop_loss == pytest.approx(104.32)

        weak = _bar(104.5, 104.8, 104.2, 104.5)
        b.process_bar("T", weak, t0 + timedelta(minutes=3))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([weak])})
        assert pos.stop_loss == pytest.approx(104.32), "floor must never loosen"
        return True

    assert asyncio.run(run())

    assert asyncio.run(run())


# ---------------------------------------------------------------------------
# orb runner suppression: VWAP thesis exit no longer kills banked runners
# ---------------------------------------------------------------------------

def _dip_below_vwap_df():
    rng = np.random.default_rng(21)
    n = 70
    up = np.linspace(100.0, 101.0, n - 8)
    drop = np.linspace(101.0, 97.5, 8)
    closes = np.concatenate([up, drop])
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp("2026-01-06 14:30", tz="UTC"), periods=n, freq="1min")
    df = pd.DataFrame({
        "open": opens,
        "high": np.maximum(opens, closes) * 1.0004,
        "low": np.minimum(opens, closes) * 0.9996,
        "close": closes,
        "volume": 50_000.0 * rng.lognormal(0, 0.25, n),
    }, index=idx)
    from app.indicators.ta import enrich
    return enrich(df)


def _pos_ctx(qty: float, initial: float | None, event_type=None, facts=None):
    pos = Position(symbol="TEST", qty=qty, avg_entry_price=100.5, market_price=98.0,
                   strategy="orb", initial_qty=initial, opened_at=datetime(2026, 1, 6, 15, 0, tzinfo=UTC))
    return StrategyContext(position=pos, equity=100_000.0, regime=None,
                           now=datetime(2026, 1, 6, 16, 0, tzinfo=UTC),
                           event_type=event_type, facts=facts)


def test_orb_runner_not_killed_by_vwap_dip():
    from app.strategies.events import detect_event_and_facts

    strat = OpeningRangeBreakout()
    df = _dip_below_vwap_df()
    assert float(df["close"].iloc[-1]) < float(df["vwap"].iloc[-1])
    event, facts = detect_event_and_facts("TEST", df)

    runner_sig = strat.on_bar(_pos_ctx(5, 10, event_type=event, facts=facts), "TEST", df)
    assert runner_sig is None, "scaled-out runner must be governed by its BE/trail stop"

    # First bar below VWAP buffers/incubates
    strat.on_bar(_pos_ctx(10, None, event_type=event, facts=facts), "TEST", df)
    # Only a distinct minute confirms thesis invalidation.
    df = df.copy()
    df.index += timedelta(minutes=1)
    full_sig = strat.on_bar(_pos_ctx(10, None, event_type=event, facts=facts), "TEST", df)
    assert full_sig is not None and full_sig.action == SignalAction.EXIT


def test_breakeven_scratch_does_not_count_as_loss():
    from datetime import timedelta

    from app.core.domain import TradeRecord

    rm = RiskManager(
        RiskConfig(symbol_cooldown_minutes=30, consecutive_loss_limit=3),
        MarketClock(always_open=True),
    )
    now = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)

    def trade(pnl, r):
        return TradeRecord(
            symbol="MU", side="long", qty=2, entry_price=100, exit_price=100,
            entry_at=now, exit_at=now, pnl=pnl, pnl_pct=0.0, r_multiple=r,
            strategy="orb",
        )

    rm.on_trade_closed(trade(0.0, 0.0), now=now)
    assert rm.consecutive_losses == 0
    assert not rm.is_symbol_in_cooldown("MU", now + timedelta(minutes=1))

    rm.on_trade_closed(trade(-20.0, -1.0), now=now)
    assert rm.consecutive_losses == 1
    assert rm.is_symbol_in_cooldown("MU", now + timedelta(minutes=1))


def test_universal_profit_protection_arms_at_1r():
    async def run():
        b = PaperBroker(starting_cash=10_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("T", 100.0, t0)

        entry = await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=4,
                                            order_type=OrderType.MARKET,
                                            stop_loss=98, reason="entry"))
        eng.recent_orders.appendleft(entry)
        await eng._drain_fills(t0)

        # +0.95R: not yet protected
        b.process_bar("T", _bar(101.8, 101.9, 101.5, 101.9), t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([_bar(101.8, 101.9, 101.5, 101.9)])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(98.0)
        assert pos.trail_stop_dist is None

        # +1R reached via a wick that closes back below it: protection must
        # still arm (the MU-momentum round-trip hole).
        b.process_bar("T", _bar(101.6, 102.1, 101.4, 101.5), t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([_bar(101.6, 102.1, 101.4, 101.5)])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(100.0)
        assert pos.trail_stop_dist is None

        # Full reversal back through entry: exits AT breakeven instead of -1R.
        b.process_bar("T", _bar(100.4, 100.5, 99.8, 99.9), t0 + timedelta(minutes=3))
        await eng._drain_fills(t0 + timedelta(minutes=3))
        assert not (await b.positions())
        assert eng.portfolio.realized_pnl == pytest.approx(0.0, abs=0.01)
        return True

    assert asyncio.run(run())


def test_peak_state_resets_between_trades(monkeypatch):
    """A prior trade's peak must never arm protection on a fresh entry."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    async def run():
        b = PaperBroker(starting_cash=10_000, slippage_bps=0, fill_market_on="immediate")
        eng = _mk_engine(b)
        t0 = NOW
        b.update_price("T", 100.0, t0)

        e1 = await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=4,
                                         order_type=OrderType.MARKET,
                                         stop_loss=98, reason="entry"))
        eng.recent_orders.appendleft(e1)
        await eng._drain_fills(t0)
        big = _bar(105, 106, 104, 105)                    # +3R peak -> ladder locks 104.8
        b.process_bar("T", big, t0 + timedelta(minutes=1))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([big])})
        assert (await b.positions())[0].stop_loss == pytest.approx(104.32)

        await b.close_position("T", reason="manual")
        await eng._drain_fills(t0 + timedelta(minutes=2))
        await eng._protect_open_winners(await b.positions(), {})   # flat tick purges

        # Fresh entry on the same symbol: +0.5R only -- no inherited ladder/BE.
        b.update_price("T", 100.0, t0 + timedelta(minutes=3))
        e2 = await b.submit(OrderRequest(symbol="T", side=OrderSide.BUY, qty=4,
                                         order_type=OrderType.MARKET,
                                         stop_loss=98, reason="entry"))
        eng.recent_orders.appendleft(e2)
        await eng._drain_fills(t0 + timedelta(minutes=3))
        small = _bar(100, 100.5, 99.9, 100.4)
        b.process_bar("T", small, t0 + timedelta(minutes=4))
        await eng._protect_open_winners(await b.positions(), {"T": pd.DataFrame([small])})
        pos = (await b.positions())[0]
        assert pos.stop_loss == pytest.approx(98.0), "stale peak leaked across trades"
        return True

    assert asyncio.run(run())


@pytest.mark.asyncio
async def test_engine_incubation_shield_suppresses_premature_exit():
    """Verify TradingEngine suppresses premature indicator exits during incubation."""
    from unittest.mock import AsyncMock, MagicMock
    from app.core.engine import TradingEngine
    from app.core.domain import Signal, SignalAction, Position
    from types import SimpleNamespace

    eng = TradingEngine.__new__(TradingEngine)
    eng.risk_config = SimpleNamespace(bot_incubation_minutes=15.0)
    eng.data = MagicMock()
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock()
    eng.risk = MagicMock()
    eng.pipeline = MagicMock()
    eng.publish = MagicMock()
    eng.insights = MagicMock()
    eng._regimes = {}
    eng._daily_sma20 = {}
    eng._mover_meta = {}
    eng._last_exits = {}
    eng._session_trade_map = MagicMock(return_value={})
    eng.clock = MagicMock(session_date=lambda now: "2026-09-30")
    eng._trail_water = {}
    eng._scaled_out_symbols = set()

    now = datetime(2026, 9, 30, 14, 0, tzinfo=UTC)
    opened_at = now - timedelta(minutes=5)  # 5 min old (inside 15m incubation)
    pos = Position(symbol="RUNNER", qty=10, avg_entry_price=100.0, market_price=99.8, stop_loss=98.0, opened_at=opened_at)  # -0.2R inside shield
    eng._current_position = AsyncMock(return_value=pos)
    eng.portfolio = SimpleNamespace(_lots={"RUNNER": SimpleNamespace(entry_ts=opened_at, strategy="momentum", qty=10)})

    # Mock single strategy returning an premature exit signal
    mock_strat = MagicMock()
    mock_strat.enabled = True
    mock_strat.name = "momentum"
    exit_sig = Signal(symbol="RUNNER", action=SignalAction.EXIT, confidence=0.8, strategy="momentum", reason="1-min dip")
    mock_strat.on_bar = MagicMock(return_value=exit_sig)
    eng.strategies = [mock_strat]

    # Mock 100 bars DataFrame
    df = pd.DataFrame({
        "open": [100.0] * 50,
        "high": [101.0] * 50,
        "low": [99.0] * 50,
        "close": [99.5] * 50,
        "volume": [1000.0] * 50,
    }, index=pd.date_range("2026-09-30 13:00", periods=50, freq="1min", tz="UTC"))
    eng.data.frame = MagicMock(return_value=df)

    await eng._evaluate_symbol("RUNNER", pos, 100_000.0, now)

    # broker.close_position must NOT have been called due to the 15-minute incubation shield!
    eng.broker.close_position.assert_not_called()


@pytest.mark.asyncio
async def test_gemini_dynamic_profit_harvest_extends_runner():
    from unittest.mock import AsyncMock, MagicMock
    from app.ai.gemini_agent import GeminiHarvestDecision

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    from app.core.domain import Order, OrderStatus
    from app.core.domain import OrderType as _OT
    b.submit = MagicMock(return_value=Order(symbol="WINNER", side=OrderSide.SELL, qty=5.0, order_type=_OT.MARKET,
                                            status=OrderStatus.FILLED, filled_qty=5.0,
                                            filled_avg_price=101.2, strategy="momentum"))
    b.resize_protective_orders = MagicMock(return_value=None)
    eng = _mk_engine(b)
    eng._bank_target_r = {}
    eng._last_harvest_eval_r = {}

    pos = Position(symbol="WINNER", qty=10, avg_entry_price=100.0, market_price=101.2, stop_loss=99.0)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["WINNER"] = lot

    # Mock Gemini Council returning EXTEND_RUNNER
    eng.gemini_council = MagicMock()
    eng.gemini_council.enabled = True
    eng.gemini_council.evaluate_profit_harvest = AsyncMock(
        return_value=GeminiHarvestDecision(
            action="EXTEND_RUNNER",
            target_r=2.5,
            confidence=0.92,
            reason="Massive continuation volume, room to run to +2.5R",
        )
    )

    df = pd.DataFrame({
        "open": [100.0, 101.0],
        "high": [100.5, 101.5],
        "low": [99.5, 100.8],
        "close": [100.2, 101.2],
        "vol_z": [0.5, 2.5],
        "vwap": [100.1, 100.4],
    })

    await eng._protect_open_winners([pos], {"WINNER": df})

    # Assert that Gemini extended target to 2.5R
    assert eng._bank_target_r["WINNER"] == 2.5
    # Assert that NO shares were sold (b.submit was NOT called)
    b.submit.assert_not_called()
    assert "WINNER" not in eng._banked_1r
    # Assert that the 1.0R rung was recorded so has_unhit_rung does not loop
    assert 1.0 in eng._harvest_rungs_hit.get("WINNER", set())

    # Simulate next tick (5 seconds later) with same price: must NOT re-evaluate or runaway counter
    await eng._protect_open_winners([pos], {"WINNER": df})
    assert eng.gemini_council.evaluate_profit_harvest.call_count == 1, "Gemini must not be spammed on every tick"
    assert eng._bank_target_r["WINNER"] == 2.5, "Target must not compound into 84R+ runaway counter"


@pytest.mark.asyncio
async def test_gemini_dynamic_profit_harvest_banks_50():
    from unittest.mock import AsyncMock, MagicMock
    from app.ai.gemini_agent import GeminiHarvestDecision

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    from app.core.domain import Order, OrderStatus
    b.submit = MagicMock(return_value=Order(symbol="WINNER", side=OrderSide.SELL, qty=5.0,
                                            order_type=OrderType.MARKET, status=OrderStatus.FILLED,
                                            filled_qty=5.0, filled_avg_price=101.2, strategy="momentum"))
    b.resize_protective_orders = MagicMock(return_value=None)
    eng = _mk_engine(b)
    eng._bank_target_r = {}
    eng._last_harvest_eval_r = {}

    pos = Position(symbol="WINNER", qty=10, avg_entry_price=100.0, market_price=101.2, stop_loss=99.0)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["WINNER"] = lot

    # Mock Gemini Council returning BANK_50
    eng.gemini_council = MagicMock()
    eng.gemini_council.enabled = True
    eng.gemini_council.evaluate_profit_harvest = AsyncMock(
        return_value=GeminiHarvestDecision(
            action="BANK_50",
            target_r=2.0,
            confidence=0.85,
            reason="Approaching overhead resistance, take 50% profit",
        )
    )

    df = pd.DataFrame({
        "open": [100.0, 101.0],
        "high": [100.5, 101.5],
        "low": [99.5, 100.8],
        "close": [100.2, 101.2],
        "vol_z": [0.5, 0.2],
        "vwap": [100.1, 100.4],
    })

    # A historical wick through the rung cannot fund a market sale after
    # the price retraces. It remains eligible when the mark recovers.
    pos.market_price = 100.4
    await eng._protect_open_winners([pos], {"WINNER": df})
    b.submit.assert_not_called()
    eng.gemini_council.evaluate_profit_harvest.assert_not_awaited()
    pos.market_price = 101.2
    await eng._protect_open_winners([pos], {"WINNER": df})

    # The rung is paid at the current mark, leaving the remaining shares open.
    assert "WINNER" in eng._banked_1r or eng._harvest_rungs_hit.get("WINNER")
    b.submit.assert_called_once()
    order_req = b.submit.call_args[0][0]
    assert order_req.qty == 3.0  # bank 1/3, runner keeps 2/3
    assert order_req.side == OrderSide.SELL


@pytest.mark.asyncio
async def test_incubation_shield_honors_profit_target_exit():
    """Verify that when a position is under 15m incubation, profit-target / normalization exits are NOT suppressed."""
    from unittest.mock import AsyncMock, MagicMock
    from app.core.engine import TradingEngine
    from app.core.domain import Signal, SignalAction, Position
    from types import SimpleNamespace

    eng = TradingEngine.__new__(TradingEngine)
    eng.risk_config = SimpleNamespace(bot_incubation_minutes=15.0)
    eng.data = MagicMock()
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock()
    eng.risk = MagicMock()
    eng.pipeline = MagicMock()
    eng.publish = MagicMock()
    eng.insights = MagicMock()
    eng._regimes = {}
    eng._daily_sma20 = {}
    eng._mover_meta = {}
    eng._last_exits = {}
    eng._session_trade_map = MagicMock(return_value={})
    eng.clock = MagicMock(session_date=lambda now: "2026-10-06")
    eng._trail_water = {}
    eng._scaled_out_symbols = set()
    eng._peak_r = {}

    now = datetime(2026, 10, 6, 14, 0, tzinfo=UTC)
    opened_at = now - timedelta(minutes=6)  # 6 min old (inside 15m incubation)
    # Position entered at 100 with stop at 98 ($2 risk). Market price is 103 (+1.5R in profit!)
    pos = Position(symbol="TARGET", qty=10, avg_entry_price=100.0, market_price=103.0, stop_loss=98.0, opened_at=opened_at)
    eng._current_position = AsyncMock(return_value=pos)
    eng.portfolio = SimpleNamespace(_lots={"TARGET": SimpleNamespace(entry_ts=opened_at, strategy="rsi2_reversion", qty=10, initial_risk_per_share=2.0)})

    # Mock RSI2 strategy returning an RSI(2) profit normalization exit signal
    mock_strat = MagicMock()
    mock_strat.enabled = True
    mock_strat.name = "rsi2_reversion"
    exit_sig = Signal(symbol="TARGET", action=SignalAction.EXIT, confidence=0.9, strategy="rsi2_reversion", reason="RSI(2) profit normalization (RSI2=95.4)", price=103.0)
    mock_strat.on_bar = MagicMock(return_value=exit_sig)
    eng.strategies = [mock_strat]

    df = pd.DataFrame({
        "open": [100.0] * 50,
        "high": [103.5] * 50,
        "low": [99.0] * 50,
        "close": [103.0] * 50,
        "volume": [1000.0] * 50,
    }, index=pd.date_range("2026-10-06 13:00", periods=50, freq="1min", tz="UTC"))
    eng.data.frame = MagicMock(return_value=df)

    await eng._evaluate_symbol("TARGET", pos, 100_000.0, now)

    # close_position MUST be called because this was a profitable target normalization exit!
    eng.broker.close_position.assert_called_once()
    assert eng.broker.close_position.call_args[0][0] == "TARGET"


@pytest.mark.asyncio
async def test_early_breakeven_protection_at_point_six_r(monkeypatch):
    """Verify that when BOT_BE_ARM_R is set to 0.60, a trade reaching +0.65R locks in breakeven."""
    monkeypatch.setenv("BOT_BE_ARM_R", "0.60")

    b = PaperBroker(starting_cash=10_000, slippage_bps=0, fill_market_on="immediate")
    eng = _mk_engine(b)
    t0 = NOW
    b.update_price("TEST", 100.0, t0)

    entry = await b.submit(OrderRequest(symbol="TEST", side=OrderSide.BUY, qty=10,
                                        order_type=OrderType.MARKET, stop_loss=98.0, reason="entry"))
    eng.recent_orders.appendleft(entry)
    await eng._drain_fills(t0)

    # Bar reaches high of 101.30 (+0.65R on $2 risk)
    b_65 = _bar(100.2, 101.3, 100.1, 101.2)
    b.process_bar("TEST", b_65, t0 + timedelta(minutes=1))
    await eng._protect_open_winners(await b.positions(), {"TEST": pd.DataFrame([b_65])})

    pos = (await b.positions())[0]
    # At +0.65R with be_arm_r=0.60, stop MUST be ratcheted to breakeven (100.0)
    assert pos.stop_loss == pytest.approx(100.0)

