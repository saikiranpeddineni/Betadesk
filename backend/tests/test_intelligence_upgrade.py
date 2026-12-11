"""DB-forensic intelligence upgrade tests (2026-12-11).

Learning expectancy sizing, decision telemetry persistence, peak-harvest
giveback/decay actions. No bans: toxic buckets size down and recover.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest

from app.brokers.base import Fill
from app.core.domain import OrderSide, Signal, SignalAction, TradeRecord
from app.core.expectancy import ExpectancyTracker
from app.core.peak import harvest_action
from app.indicators.ta import enrich
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars

MON_1030 = datetime(2026, 12, 7, 15, 30, tzinfo=UTC)   # Monday 10:30 ET
FRI_1030 = datetime(2026, 12, 11, 15, 30, tzinfo=UTC)  # Friday 10:30 ET


def test_expectancy_priors_rank_proven_edges():
    t = ExpectancyTracker()
    orb_long_mon = t.multiplier("orb", True, time(10, 30), weekday=0, now=MON_1030)
    news_long_fri = t.multiplier("news_breakout", True, time(10, 30), weekday=4, now=FRI_1030)
    orb_short_morning = t.multiplier("orb", False, time(10, 30), weekday=2, now=MON_1030)
    orb_short_open = t.multiplier("orb", False, time(9, 35), weekday=2, now=MON_1030)
    assert orb_long_mon < 0.75 < news_long_fri
    assert orb_short_morning > orb_short_open  # 09:30 bucket toxic, 10-11 shorts strong
    assert orb_long_mon >= 0.45  # derisked, never banned


def test_expectancy_learns_and_recovers():
    t = ExpectancyTracker()
    before = t.multiplier("orb", True, time(10, 30), weekday=0, now=MON_1030)
    for i in range(60):  # ORB longs start proving themselves
        t.record("orb", True, 1.0, entry_at=MON_1030 + timedelta(days=i % 5), symbol="AAPL")
    after = t.multiplier("orb", True, time(10, 30), weekday=0, now=MON_1030)
    assert after > before + 0.25
    # And a proven bucket that turns toxic gets trimmed.
    t2 = ExpectancyTracker()
    good = t2.multiplier("news_breakout", True, time(10, 30), weekday=4, now=FRI_1030)
    for i in range(60):
        t2.record("news_breakout", True, -1.0, entry_at=FRI_1030, symbol="MSFT")
    assert t2.multiplier("news_breakout", True, time(10, 30), weekday=4, now=FRI_1030) < good - 0.25


def test_expectancy_state_roundtrip_and_decay():
    t = ExpectancyTracker()
    for _ in range(10):
        t.record("orb", False, 0.5, entry_at=MON_1030, symbol="MU")
    state = t.to_state()
    t2 = ExpectancyTracker()
    t2.load_state(state)
    assert t2.multiplier("orb", False, time(10, 30), weekday=0, symbol="MU", now=MON_1030) == \
        pytest.approx(t.multiplier("orb", False, time(10, 30), weekday=0, symbol="MU", now=MON_1030))
    # 90 days later evidence has decayed toward prior.
    later = MON_1030 + timedelta(days=90)
    fresh = ExpectancyTracker().multiplier("orb", False, time(10, 30), weekday=0, symbol="MU", now=later)
    decayed = t2.multiplier("orb", False, time(10, 30), weekday=0, symbol="MU", now=later)
    assert abs(decayed - fresh) < abs(
        t.multiplier("orb", False, time(10, 30), weekday=0, symbol="MU", now=MON_1030) - fresh)


def test_harvest_action_giveback_decay_scratch():
    # Peaked 1R, gave back >50%, decaying -> bank tranche, runner rides.
    assert harvest_action(0.4, 1.0, 0.6) == "harvest_tranche"
    # Peaked 0.6R, now red, decaying -> exit before full fade loss.
    assert harvest_action(-0.1, 0.6, 0.6) == "exit"
    # Healthy runner: high peak, low decay -> untouched.
    assert harvest_action(1.8, 2.0, 0.2) is None
    # Exhaustion in profit.
    assert harvest_action(0.5, 0.55, 0.8) == "harvest_tranche"
    # Underwater + decay -> thesis exit; aged nowhere trade -> scratch.
    assert harvest_action(-0.4, 0.1, 0.8) == "exit"
    assert harvest_action(-0.35, 0.1, 0.6, age_minutes=20) == "scratch"
    # Young trade gets room.
    assert harvest_action(-0.2, 0.1, 0.6, age_minutes=5) is None


def test_trade_record_telemetry_and_capture():
    pt = PortfolioTracker()
    pt.on_fill(Fill(order_id="1", symbol="AAPL", side=OrderSide.BUY, qty=100,
                    price=100.0, strategy="orb", ts=MON_1030))
    pt.note_stop("AAPL", 98.0)
    pt.note_telemetry("AAPL", {"ai_verdict": "APPROVED", "ai_confidence": 0.8,
                               "ml_probability": 0.7, "quality_multiplier": 1.2,
                               "predicted_peak": 103.0})
    pt.update_excursion("AAPL", 1.0)   # peaked +1R
    pt.update_excursion("AAPL", -0.2)  # MAE
    trade = pt.on_fill(Fill(order_id="2", symbol="AAPL", side=OrderSide.SELL, qty=100,
                            price=101.0, strategy="orb", reason="decay harvest",
                            ts=MON_1030 + timedelta(minutes=30)))
    assert trade is not None
    assert trade.ai_verdict == "APPROVED" and trade.ml_probability == 0.7
    assert trade.quality_multiplier == 1.2 and trade.predicted_peak == 103.0
    assert trade.mfe_r == 1.0 and trade.mae_r == -0.2
    assert trade.capture_ratio == pytest.approx(0.5, abs=0.01)
    # Old payloads without telemetry still load (migration-safe).
    old = TradeRecord.model_validate({k: v for k, v in trade.model_dump().items()
                                      if k not in ("ai_verdict", "capture_ratio", "mfe_r")})
    assert old.ai_verdict is None


def test_risk_order_carries_telemetry(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    bars = enrich(make_bars(120, price=100.0))
    price = float(bars["close"].iloc[-1])
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8,
                 strategy="news_breakout", reason="test", price=price,
                 stop_loss=price - 2.0, ai_verdict="APPROVED", ai_confidence=0.85,
                 ml_probability=0.72)
    ctx = AccountContext(equity=100_000.0, cash=100_000.0, positions=[], day_pnl=0.0,
                         session_start_equity=100_000.0, peak_equity=100_000.0,
                         day_trades_today=0, is_paper=True)
    decision = rm.evaluate_entry(sig, ctx, bars, now=MID_SESSION)
    assert decision.approved, decision.reason
    o = decision.order
    assert o.ai_verdict == "APPROVED" and o.ai_confidence == 0.85
    assert o.ml_probability == 0.72
    assert o.quality_multiplier is not None and 0.4 <= o.quality_multiplier <= 1.6
    assert o.predicted_peak is not None and o.predicted_peak > price


def test_risk_learns_from_closed_trades(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8,
                 strategy="orb", reason="t", price=100.0, stop_loss=98.0)
    bars = enrich(make_bars(120, price=100.0))
    before = rm.learned_quality_multiplier(sig, bars, time(10, 30), weekday=0, now=MON_1030)
    for _ in range(40):
        rm.on_trade_closed(TradeRecord(
            symbol="AAPL", side="long", qty=10, entry_price=100.0, exit_price=102.0,
            entry_at=MON_1030, exit_at=MON_1030 + timedelta(minutes=30),
            pnl=20.0, pnl_pct=2.0, r_multiple=1.0, strategy="orb",
            exit_reason="target"), now=MON_1030)
    after = rm.learned_quality_multiplier(sig, bars, time(10, 30), weekday=0, now=MON_1030)
    assert after > before
    # Learned state persists through risk_state snapshot.
    state = rm.get_risk_state()
    rm2 = RiskManager(risk_config, open_clock)
    rm2.restore_risk_state(state)
    assert rm2.learned_quality_multiplier(sig, bars, time(10, 30), weekday=0, now=MON_1030) == \
        pytest.approx(after, abs=0.02)


def test_reentry_factor_adaptive_not_banned(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    assert rm.reentry_factor("AAPL") == 1.0
    rm.entries_today_by_symbol["AAPL"] = 1
    assert rm.reentry_factor("AAPL") == 1.05   # 2nd entry: DB-positive
    rm.entries_today_by_symbol["AAPL"] = 2
    assert rm.reentry_factor("AAPL") == 0.7    # 3rd+: derisk, not ban
    rm.symbol_fast_failures["AAPL"] = 1
    assert rm.reentry_factor("AAPL") == pytest.approx(0.42)
    rm.roll_session(MON_1030.date())
    assert rm.reentry_factor("AAPL") == 1.0    # fresh session, full opportunity
