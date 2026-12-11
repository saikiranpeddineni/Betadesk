"""Regression tests for the 2026-08 hardening pass."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.backtest.metrics import compute_metrics
from app.brokers.paper import PaperBroker
from app.core.domain import OrderRequest, OrderSide, OrderType, Signal, SignalAction
from app.core.engine import TradingEngine
from app.core.scanner import ScannerOutcome
from app.strategies.base import Strategy, register
from app.strategies.pipeline import SignalPipeline
from tests.conftest import make_bars

# --------------------------------------------------------------------------
# C3: duplicate strategy registration must fail loudly
# --------------------------------------------------------------------------

def test_duplicate_strategy_registration_raises():
    with pytest.raises(ValueError, match="Duplicate strategy name"):

        @register
        class _DupMomentum(Strategy):
            name = "momentum"

            def on_bar(self, ctx, symbol, df):  # noqa: ANN001
                return None


# --------------------------------------------------------------------------
# C1: the ML pipeline gate actually gates and resolves conflicts
# --------------------------------------------------------------------------

def _mk_signal(strategy: str, action=SignalAction.ENTER_LONG, conf: float = 0.8) -> Signal:
    return Signal(
        symbol="TEST", action=action, confidence=conf, strategy=strategy,
        reason="test", price=100.0,
    )


class _FakeModel:
    """Deterministic scorer so tests don't depend on heuristic probabilities."""

    def __init__(self, p: float = 0.9) -> None:
        self.p = p

    def score_action(self, features, action):  # noqa: ANN001
        return self.p


def test_pipeline_derisks_below_threshold(tmp_path):
    pipe = SignalPipeline(_FakeModel(p=0.1), ml_threshold=0.5)
    accepted, rejected = pipe.process("TEST", make_bars(50), [_mk_signal("momentum")], None)
    assert len(accepted) == 1  # ML low score derisks, never blocks
    assert 0.30 <= accepted[0].dynamic_size_multiplier < 1.0


def test_pipeline_conflict_resolution_picks_best_score():
    pipe = SignalPipeline(_FakeModel(p=0.9), ml_threshold=0.0)
    sigs = [_mk_signal("momentum", conf=0.9), _mk_signal("orb", conf=0.8)]
    accepted, rejected = pipe.process("TEST", make_bars(50), sigs, None)
    assert len(accepted) == 1
    assert accepted[0].strategy == "momentum"
    assert any("lost conflict" in why for _, why in rejected)


def test_pipeline_never_blocks_exits(tmp_path):
    pipe = SignalPipeline(_FakeModel(p=0.1), ml_threshold=0.99)
    exit_sig = _mk_signal("momentum", action=SignalAction.EXIT)
    accepted, _ = pipe.process("TEST", make_bars(50), [exit_sig], None)
    assert accepted == [exit_sig]


# --------------------------------------------------------------------------
# H1/H3: paper broker tracks initial_qty through scale-outs
# --------------------------------------------------------------------------

def test_paper_initial_qty_survives_partial_exit():
    b = PaperBroker(starting_cash=100_000.0, fill_market_on="immediate")
    ts = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)
    b.update_price("TEST", 100.0, ts)

    async def run():
        req = OrderRequest(symbol="TEST", side=OrderSide.BUY, qty=10, order_type=OrderType.MARKET)
        await b.submit(req)
        b.drain_fills()
        pos = (await b.positions())[0]
        assert pos.initial_qty == 10
        # Scale out half via a direct close-style sell of 5
        sell = OrderRequest(symbol="TEST", side=OrderSide.SELL, qty=5, order_type=OrderType.MARKET)
        await b.submit(sell)
        b.drain_fills()
        return (await b.positions())[0]

    import asyncio
    pos = asyncio.run(run())
    assert pos.qty == 5
    assert pos.initial_qty == 10  # runner condition can now fire correctly


# --------------------------------------------------------------------------
# H5: escalating per-symbol cooldowns after repeat losses
# --------------------------------------------------------------------------

def test_symbol_cooldown_escalates_on_repeat_losses(open_clock):
    from datetime import timedelta

    from app.config import RiskConfig
    from app.core.domain import TradeRecord
    from app.risk.manager import RiskManager

    cfg = RiskConfig(symbol_cooldown_minutes=30, symbol_cooldown_escalation=True)
    rm = RiskManager(cfg, open_clock)
    now = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)

    def loss():
        return TradeRecord(
            symbol="MU", side="long", qty=1, entry_price=100, exit_price=99,
            entry_at=now, exit_at=now, pnl=-10.0, pnl_pct=-1.0, strategy="orb",
        )

    rm.on_trade_closed(loss(), now=now)
    assert rm.is_symbol_in_cooldown("MU", now + timedelta(minutes=31)) is False
    # streak 2 -> doubled cooldown window (60m from the second loss)
    rm.on_trade_closed(loss(), now=now)
    later = now + timedelta(minutes=45)
    assert rm.is_symbol_in_cooldown("MU", later) is True
    # A win resets the escalation
    win = TradeRecord(
        symbol="MU", side="long", qty=1, entry_price=100, exit_price=101,
        entry_at=now, exit_at=now, pnl=10.0, pnl_pct=1.0, strategy="orb",
    )
    rm.on_trade_closed(win, now=now)
    assert rm.symbol_loss_streaks.get("MU", 0) == 0


def test_entry_block_window_derisks(open_clock):
    from app.config import RiskConfig
    from app.risk.manager import RiskManager

    cfg = RiskConfig(entry_block_windows="10:00-10:30")
    rm = RiskManager(cfg, open_clock)
    inside = datetime(2026, 1, 6, 15, 15, tzinfo=UTC)   # 10:15 ET
    outside = datetime(2026, 1, 6, 16, 15, tzinfo=UTC)  # 11:15 ET
    sig = _mk_signal("momentum")
    d_in = rm.is_entry_permitted(sig, now=inside)
    d_out = rm.is_entry_permitted(sig, now=outside)
    assert d_in.approved and d_out.approved  # no-halt: window derisks only
    assert rm.risk_appetite(None, sig, inside) < rm.risk_appetite(None, sig, outside)


# --------------------------------------------------------------------------
# Metrics: Sortino uses full-sample downside deviation (finite & ordered)
# --------------------------------------------------------------------------

def test_sortino_finite_and_reasonable():
    t0 = datetime(2026, 1, 6, tzinfo=UTC)
    eqs = [100_000.0, 101_000.0, 99_500.0, 102_000.0, 101_000.0, 103_000.0]
    curve = [(t0 + pd.Timedelta(days=i), e) for i, e in enumerate(eqs)]
    m = compute_metrics(curve, [], 100_000.0)
    assert m["sortino"] is not None
    assert np.isfinite(m["sortino"])
    assert m["sortino"] > 0


def test_screener_flag_disables_mover_injection():
    import asyncio
    from types import SimpleNamespace

    from app.core.scanner import MarketScanner

    class _P:
        name = "synthetic"

    scanner = MarketScanner(
        data_manager=SimpleNamespace(provider=_P()),
        core_watchlist=["SPY"],
        use_screener=False,
    )
    movers = asyncio.run(scanner._fetch_alpaca_movers(datetime.now(UTC)))
    assert movers == []


def test_settings_exposes_screener_flag(tmp_path):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app

    settings = Settings(
        ALPHADESK_MODE="demo",
        DATA_PROVIDER="synthetic",
        ALPHADESK_DB_PATH=str(tmp_path / "test.db"),
        DEFAULT_WATCHLIST="SPY,QQQ",
        DEMO_BAR_SECONDS=3600,
    )
    with TestClient(create_app(settings)) as client:
        body = client.get("/api/settings").json()
    assert "enable_mover_screener" in body
    assert body["enable_mover_screener"] is True


def test_engine_feeds_mover_context_to_strategies():
    """Scanner candidates must surface as mover bias + rs_score in StrategyContext."""
    from types import SimpleNamespace

    engine = object.__new__(TradingEngine)
    engine._mover_meta = {}
    engine.scanner = SimpleNamespace(_last_candidates={
        "AAA": {"intraday_pct": 5.0},
        "BBB": {"intraday_pct": -3.0},
        "CCC": {"intraday_pct": 0.2},
    })

    class _Out:
        outcome = None
        symbols: list = []
        async def run(self, as_of=None):  # noqa: ANN001
            return ScannerOutcome.SUCCESS_EMPTY, []

    fake = _Out()
    # _update_mover_meta reads scanner._last_candidates directly
    TradingEngine._update_mover_meta(engine)
    meta = engine._mover_meta
    assert meta["AAA"]["rs_score"] == 1.0 and meta["BBB"]["rs_score"] == 0.0
    assert abs(meta["CCC"]["rs_score"] - 0.5) < 0.01


def test_risk_config_fully_customizable():
    from app.config import RiskConfig

    cfg = RiskConfig(
        risk_per_trade_pct=1.7,
        max_position_pct=60,
        max_open_positions=9,
        max_daily_loss_pct=4.0,
        max_drawdown_pct=45,
    )
    assert cfg.risk_per_trade_pct == 1.7
    assert cfg.max_position_pct == 60
    assert cfg.max_open_positions == 9
    assert cfg.max_daily_loss_pct == 4.0
    assert cfg.max_drawdown_pct == 45


def test_offline_spy_fallback_sideways_chop():
    """Verify DynamicMarketRegimeEngine defaults to SIDEWAYS_CHOP when SPY data is absent."""
    import pandas as pd

    from app.ai.regime import DynamicMarketRegimeEngine
    from app.core.domain import Regime

    engine = DynamicMarketRegimeEngine()
    empty_spy = pd.DataFrame()
    watchlist_regimes = {"AAPL": Regime.RANGE, "MSFT": Regime.RANGE, "NVDA": Regime.RANGE}

    regime, meta = engine.detect_macro_market_condition(empty_spy, watchlist_regimes)
    assert regime == "SIDEWAYS_CHOP"
    assert "defensive SIDEWAYS_CHOP" in meta.get("reason", "")


def test_strategy_expectancy_risk_weighting(risk_config, open_clock):
    """Verify news_breakout receives higher risk allocation than orb for the same stop distance."""
    from app.core.domain import Signal, SignalAction
    from app.indicators.ta import enrich
    from app.risk.manager import AccountContext, RiskManager
    from tests.conftest import MID_SESSION, make_bars

    risk_config.enable_strategy_risk_multipliers = True
    risk_config.strategy_risk_multipliers = {"news_breakout": 1.25, "orb": 0.85}
    rm = RiskManager(risk_config, open_clock)
    bars = enrich(make_bars(120, price=100.0))

    price = float(bars["close"].iloc[-1])
    stop = price - 5.0

    sig_news = Signal(
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.8,
        strategy="news_breakout",
        price=price,
        stop_loss=stop,
    )
    sig_orb = Signal(
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.8,
        strategy="orb",
        price=price,
        stop_loss=stop,
    )

    act_ctx = AccountContext(
        equity=100_000.0,
        cash=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
        is_paper=True,
    )

    dec_news = rm.evaluate_entry(sig_news, act_ctx, bars, now=MID_SESSION)
    dec_orb = rm.evaluate_entry(sig_orb, act_ctx, bars, now=MID_SESSION)

    assert dec_news.approved and dec_orb.approved
    # news_breakout has 1.25x edge multiplier, orb has 0.85x
    assert dec_news.order.qty > dec_orb.order.qty
    assert dec_news.order.qty > dec_orb.order.qty * 1.4  # learned expectancy + static weighting
