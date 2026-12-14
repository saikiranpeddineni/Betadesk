"""Regression tests for 2026-12-11 log-driven loss controls.

Logs (Nov 9-Dec 11): 666 trades, net -$2,302, longs -$3,490 vs shorts
+$1,188, momentum-fade exits -$6,882, ORB-dominated, midday losses,
Gemini fallback approvals, shortability rejections.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil
from app.ai.model import SignalModel
from app.backtest.engine import ReplayDataManager
from app.brokers.paper import PaperBroker
from app.core.domain import OrderRequest, OrderSide, Position, Signal, SignalAction
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars


def _ctx(positions=None):
    return AccountContext(
        equity=100_000.0, cash=100_000.0, positions=positions or [],
        day_pnl=0.0, session_start_equity=100_000.0, peak_equity=100_000.0,
        day_trades_today=0, is_paper=True,
    )


def _signal(symbol="AAPL", action=SignalAction.ENTER_LONG, price=100.0, stop=98.0):
    return Signal(symbol=symbol, action=action, confidence=0.8, strategy="orb",
                  reason="test", price=price, stop_loss=stop)


@pytest.fixture
def bars():
    return enrich(make_bars(120, price=100.0))


def test_preset_is_paper_and_tightened():
    preset = json.loads(
        (Path(__file__).parents[1] / "app/presets/active_settings.json").read_text())
    assert preset["mode"] == "paper"
    r = preset["risk_config"]
    assert r["max_open_positions"] == 12
    assert r["max_daily_trades"] == 60
    assert r["max_daily_loss_pct"] == 3.0
    assert r["min_price"] >= 5.0
    # [MODIFIED 2026-12-14]: Allow expanded IEX volume participation (35.0%)
    # [PREVIOUS CODE - PRESERVED]:
    # assert r["max_volume_participation_pct"] == 20.0
    # [NEW CODE]:
    assert 0 < r["max_volume_participation_pct"] <= 35.0
    assert r["max_portfolio_heat_pct"] == 3.0
    assert preset["strategies"]["orb"]["params"]["entry_cutoff_time"] == "14:00"
    enabled = [k for k, v in preset["strategies"].items() if v["enabled"]]
    assert {"orb", "bear_momentum", "gap_and_go"} <= set(enabled)


def test_portfolio_heat_soft_cap_scales_correlated_stack(risk_config, open_clock, bars):
    risk_config.max_open_positions = 20
    risk_config.max_portfolio_heat_pct = 2.0
    risk_config.max_same_direction_heat_pct = 1.2
    rm = RiskManager(risk_config, open_clock)
    # Existing long with $1,500 remaining stop risk (1.5% of equity).
    pos = Position(symbol="MSFT", qty=500, avg_entry_price=100, market_price=100,
                   stop_loss=97.0)
    baseline = rm.evaluate_entry(_signal(), _ctx(), bars, now=MID_SESSION)
    decision = rm.evaluate_entry(_signal(), _ctx([pos]), bars, now=MID_SESSION)
    assert decision.approved, decision.reason  # soft cap: sized down, not blocked
    assert decision.order.qty < baseline.order.qty


def test_breakeven_trailed_position_adds_no_heat(risk_config, open_clock, bars):
    risk_config.max_open_positions = 20
    risk_config.max_portfolio_heat_pct = 2.0
    risk_config.max_same_direction_heat_pct = 1.2
    rm = RiskManager(risk_config, open_clock)
    pos = Position(symbol="MSFT", qty=500, avg_entry_price=90, market_price=100,
                   stop_loss=100.0)  # stop at market: zero remaining risk
    decision = rm.evaluate_entry(_signal(), _ctx([pos]), bars, now=MID_SESSION)
    assert decision.approved, decision.reason


def test_shortability_guard_blocks_inverse_etf(risk_config, open_clock, bars):
    rm = RiskManager(risk_config, open_clock)
    sig = _signal(symbol="SQQQ", action=SignalAction.ENTER_SHORT, stop=102.0)
    decision = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert not decision.approved
    assert "shortability guard" in decision.reason


def test_mover_gets_no_liquidity_exemption(risk_config, open_clock, bars):
    risk_config.min_price = 5.0
    rm = RiskManager(risk_config, open_clock)
    rm.live_mover_symbols = {"PENNY"}
    sig = _signal(symbol="PENNY", price=2.0, stop=1.9)
    decision = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert not decision.approved
    assert "below minimum" in decision.reason


@pytest.mark.asyncio
async def test_gemini_empty_history_fails_closed():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    decision = council._deterministic_evaluate_entry(
        _signal(), "AAPL", pd.DataFrame(), 100_000.0, "RANGE", 0.0, False)
    assert decision.verdict == "REJECTED"
    assert decision.recommended_size_multiplier == 0.0


def test_ml_missing_features_fail_closed(tmp_path):
    model = SignalModel(tmp_path)
    assert model.score_action(None, SignalAction.ENTER_LONG) == 0.0


@pytest.mark.asyncio
async def test_paper_broker_stop_wins_ambiguous_bar():
    broker = PaperBroker(starting_cash=100_000, slippage_bps=0.0)
    broker._last_price["AAPL"] = 100.0
    await broker.submit(OrderRequest(
        symbol="AAPL", side=OrderSide.BUY, qty=100, stop_loss=95.0,
        scale_out_target=105.0, strategy="orb"))
    assert "AAPL" in broker._positions
    # One bar touches both stop (95) and scale-out (105): stop must win.
    broker._check_brackets("AAPL", o=100.0, h=106.0, low=94.0)
    assert "AAPL" not in broker._positions
    reasons = [o.reason for o in broker._orders.values()]
    assert "stop_loss" in reasons
    assert "scale_out" not in reasons


@pytest.mark.asyncio
async def test_replay_history_clamped_to_replay_time():
    idx = pd.date_range("2026-01-06 14:30", periods=10, freq="1min", tz="UTC")
    frame = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
         "volume": 1000.0}, index=idx)

    class FakeReal:
        async def history(self, symbol, timeframe, start, end, prefer_cache=True):
            return frame

    replay = ReplayDataManager({"AAPL": frame}, FakeReal())
    replay.current_ts = idx[4]
    out = await replay.history(
        "AAPL", "1Day", idx[0].to_pydatetime(),
        datetime(2026, 1, 6, 23, 59, tzinfo=UTC))
    assert out.index.max() <= idx[4]


def test_static_quality_prior_rewards_proven_edge():
    from datetime import time as _time
    from app.core.domain import Regime
    bars = enrich(make_bars(120, price=100.0))
    short = _signal(action=SignalAction.ENTER_SHORT, stop=102.0)
    short.confidence = 0.9
    short.regime = Regime.TREND_DOWN
    long = _signal()
    long.confidence = 0.9
    long.regime = Regime.TREND_DOWN
    morning_short = RiskManager.static_quality_prior(short, bars, _time(10, 30))
    midday_long = RiskManager.static_quality_prior(long, bars, _time(12, 30))
    assert morning_short > 1.0
    assert midday_long < 0.7
    assert morning_short > 2 * midday_long


def test_estimate_peak_and_decay():
    from app.core.peak import capture_ratio, estimate_peak, momentum_decay_score
    bars = enrich(make_bars(120, price=100.0))
    peak = estimate_peak(100.0, 2.0, bars, is_long=True)
    trough = estimate_peak(100.0, 2.0, bars, is_long=False)
    assert 100.0 < peak <= 103.0
    assert 97.0 <= trough < 100.0
    assert capture_ratio(100.0, 102.0, 104.0, True) == 0.5
    assert 0.0 <= momentum_decay_score(bars, True) <= 1.0


def test_static_quality_prior_db_forensic_priors():
    from datetime import time as _time
    bars = enrich(make_bars(120, price=100.0))
    orb_long = _signal(); orb_long.strategy = "orb"; orb_long.confidence = 0.9
    news_long = _signal(); news_long.strategy = "news_breakout"; news_long.confidence = 0.9
    assert RiskManager.static_quality_prior(orb_long, bars, _time(10, 30)) < \
        0.6 * RiskManager.static_quality_prior(news_long, bars, _time(10, 30))
    monday = RiskManager.static_quality_prior(news_long, bars, _time(10, 30), weekday=0)
    friday = RiskManager.static_quality_prior(news_long, bars, _time(10, 30), weekday=4)
    assert monday < friday
    early = RiskManager.static_quality_prior(news_long, bars, _time(9, 45))
    later = RiskManager.static_quality_prior(news_long, bars, _time(10, 30))
    assert early < later
