"""No-halt dynamic decision-making regression tests (2026-12-11).

Sai directive: no halts, bot never stops trading by rule, it dynamically
decides what to trade. Former halts/blocks must derisk sizing toward the
appetite floor and reserve overflow capacity for top-expectancy setups.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Position, Signal, SignalAction, TradeRecord
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars


def _cfg(**kw) -> RiskConfig:
    base = dict(
        risk_per_trade_pct=0.5, max_dollar_risk=400.0, max_position_pct=20.0,
        max_open_positions=12, max_daily_trades=60, max_daily_loss_pct=3.0,
        max_drawdown_pct=15.0, consecutive_loss_limit=6, cooldown_minutes=15,
        symbol_cooldown_minutes=30, strategy_consecutive_loss_limit=4,
        strategy_cooldown_minutes=20, entry_block_windows="09:30-09:45",
        no_entry_minutes_before_close=60, flatten_minutes_before_close=5,
        min_price=5.0, min_avg_dollar_volume=1000.0,
        enable_daily_profit_lock=True, daily_profit_target_pct=2.0,
        daily_profit_lock_arm_pct=1.5, daily_profit_lock_arm_dollars=1500.0,
        daily_profit_lock_giveback_pct=40.0,
        max_portfolio_heat_pct=3.0, max_same_direction_heat_pct=2.0,
    )
    base.update(kw)
    return RiskConfig(**base)


def _ctx(positions=None, day_pnl=0.0, equity=100_000.0, peak=100_000.0,
         day_trades=0) -> AccountContext:
    return AccountContext(
        equity=equity, cash=equity, buying_power=equity,
        positions=positions or [], day_pnl=day_pnl,
        session_start_equity=100_000.0, peak_equity=peak,
        session_peak_equity=peak, day_trades_today=day_trades, is_paper=True)


def _sig(confidence=0.9, symbol="AAPL") -> Signal:
    return Signal(symbol=symbol, action=SignalAction.ENTER_LONG,
                  confidence=confidence, strategy="momentum",
                  reason="top setup", price=100.0, stop_loss=98.0,
                  take_profit=105.0)


@pytest.fixture
def bars():
    return enrich(make_bars(120, price=100.0))


def _rm(cfg=None, clock=None) -> RiskManager:
    return RiskManager(cfg or _cfg(), clock or MarketClock(always_open=True))


def _baseline_qty(bars) -> float:
    d = _rm().evaluate_entry(_sig(), _ctx(), bars, now=MID_SESSION)
    assert d.approved, d.reason
    return d.order.qty


def test_large_daily_loss_derisks_but_never_halts(bars):
    rm = _rm()
    ctx = _ctx(day_pnl=-6_000.0, equity=94_000.0)  # -6%, 2x old daily halt
    assert rm.check_halts(ctx, now=MID_SESSION) is None
    assert not rm.hard_halted and not rm.daily_halted
    assert 0.30 <= rm.risk_appetite(ctx, _sig(), MID_SESSION) < 0.75
    d = rm.evaluate_entry(_sig(), ctx, bars, now=MID_SESSION)
    assert d.approved, d.reason
    assert 1 <= d.order.qty < _baseline_qty(bars)


def test_drawdown_beyond_old_kill_switch_still_trades(bars):
    rm = _rm()
    ctx = _ctx(equity=78_000.0, peak=100_000.0, day_pnl=-1_000.0)  # 22% dd
    assert rm.check_halts(ctx, now=MID_SESSION) is None
    assert not rm.hard_halted
    d = rm.evaluate_entry(_sig(), ctx, bars, now=MID_SESSION)
    assert d.approved, d.reason
    assert 1 <= d.order.qty < _baseline_qty(bars)


def test_losing_streak_and_cooldown_derisk_and_recover(bars):
    rm = _rm()
    loss = TradeRecord(symbol="MSFT", side="long", qty=10, entry_price=100,
                       exit_price=98, entry_at=MID_SESSION, exit_at=MID_SESSION,
                       pnl=-200.0, pnl_pct=-2.0, r_multiple=-1.0,
                       strategy="momentum")
    for i in range(8):
        rm.on_trade_closed(loss.model_copy(update={"id": f"loss-{i}"}), now=MID_SESSION)
    assert rm.in_cooldown(MID_SESSION)  # former pause window is active...
    d = rm.evaluate_entry(_sig(), _ctx(day_pnl=-1_600.0), bars, now=MID_SESSION)
    assert d.approved, d.reason  # ...but entries still happen, smaller
    assert d.order.qty < _baseline_qty(bars)
    stressed = rm.risk_appetite(_ctx(day_pnl=-1_600.0), _sig(), MID_SESSION)
    # Recovery: cooldown window elapses and a win resets the streak.
    win = loss.model_copy(update={"pnl": 300.0, "pnl_pct": 3.0, "r_multiple": 1.5, "id": "win-1"})
    rm.on_trade_closed(win, now=MID_SESSION + timedelta(minutes=31))
    recovered = rm.risk_appetite(
        _ctx(day_pnl=0.0), _sig(), MID_SESSION + timedelta(minutes=31))
    assert recovered > stressed


def test_profit_target_and_giveback_derisk_not_lock(bars):
    rm = _rm()
    ctx = _ctx(day_pnl=2_500.0, equity=102_500.0)  # past 2% target
    assert rm.check_halts(ctx, now=MID_SESSION) is None
    assert rm.risk_appetite(ctx, _sig(), MID_SESSION) == pytest.approx(0.85)
    d = rm.evaluate_entry(_sig(), ctx, bars, now=MID_SESSION)
    assert d.approved, d.reason
    # Giveback from peak: appetite drops further, still no lock/flatten.
    rm2 = _rm()
    rm2.check_halts(_ctx(day_pnl=2_000.0, equity=102_000.0), now=MID_SESSION)
    giveback_ctx = _ctx(day_pnl=500.0, equity=100_500.0)
    assert rm2.check_halts(giveback_ctx, now=MID_SESSION) is None
    assert rm2.risk_appetite(giveback_ctx, _sig(), MID_SESSION) < 0.85
    d2 = rm2.evaluate_entry(_sig(), giveback_ctx, bars, now=MID_SESSION)
    assert d2.approved, d2.reason


def test_nominal_position_and_trade_counts_are_soft(bars):
    cfg = _cfg(max_open_positions=2, max_daily_trades=2)
    rm = _rm(cfg)
    positions = [Position(symbol=s, qty=10, avg_entry_price=100,
                          market_price=100, stop_loss=99.0)
                 for s in ("MSFT", "NVDA", "AMD")]
    ctx = _ctx(positions=positions, day_trades=25)
    d = rm.evaluate_entry(_sig(), ctx, bars, now=MID_SESSION)
    assert d.approved, d.reason  # top setup trades beyond nominal capacity
    assert d.order.qty < _baseline_qty(bars)
    rm.participation.submitted_today["momentum"] = 5  # weak setup is not a probe
    weak = rm.evaluate_entry(_sig(confidence=0.40, symbol="TSLA"), ctx, bars,
                             now=MID_SESSION)
    # Selection tightening (2026-12-11): weak overflow beyond the bounded
    # budget is not selected (191 trades/day overtrading fix); top setups
    # above still trade — selection, not a halt.
    assert not weak.approved and "selection:" in weak.reason


def test_heat_overflow_scales_down_top_setup(bars):
    rm = _rm()
    pos = Position(symbol="MSFT", qty=500, avg_entry_price=100,
                   market_price=100, stop_loss=94.0)  # $3,000 heat = cap
    d = rm.evaluate_entry(_sig(), _ctx(positions=[pos]), bars, now=MID_SESSION)
    assert d.approved, d.reason
    assert d.order.qty < _baseline_qty(bars)


def test_symbol_lockout_becomes_derisk(bars):
    rm = _rm()
    rm.symbol_loss_streaks["AAPL"] = 3
    rm.symbol_daily_loss_count["AAPL"] = 3
    rm.symbol_daily_pnl["AAPL"] = -1_200.0
    rm.symbol_daily_trades["AAPL"] = 9
    rm.symbol_cooldowns["AAPL"] = MID_SESSION + timedelta(minutes=20)
    d = rm.evaluate_entry(_sig(), _ctx(), bars, now=MID_SESSION)
    assert d.approved, d.reason
    assert 1 <= d.order.qty < _baseline_qty(bars)


def test_opening_and_closing_windows_derisk_not_block(bars):
    clock = MarketClock(always_open=False)
    rm = _rm(_cfg(max_bar_age_minutes=0.0), clock=clock)
    opening = datetime(2026, 1, 6, 14, 32, tzinfo=UTC)   # 09:32 ET
    closing = datetime(2026, 1, 6, 20, 30, tzinfo=UTC)   # 15:30 ET
    for when in (opening, closing):
        assert rm.is_entry_permitted(_sig(), now=when).approved
        d = rm.evaluate_entry(_sig(), _ctx(), bars, now=when)
        assert d.approved, (when, d.reason)
        assert d.order.qty < _baseline_qty(bars)


def test_appetite_floor_never_zero_under_extreme_stress(bars):
    rm = _rm()
    rm.consecutive_losses = 20
    ctx = _ctx(day_pnl=-20_000.0, equity=60_000.0, peak=100_000.0)
    assert rm.risk_appetite(ctx, _sig(), MID_SESSION) >= 0.30
    d = rm.evaluate_entry(_sig(), ctx, bars, now=MID_SESSION)
    assert d.approved, d.reason
    assert d.order.qty >= 1


def test_manual_kill_switch_is_the_only_hard_stop(bars):
    rm = _rm()
    rm.set_manual_kill_switch(True, "Sai manual stop")
    d = rm.evaluate_entry(_sig(), _ctx(), bars, now=MID_SESSION)
    assert not d.approved and "manual kill switch" in d.reason
    rm.reset_hard_halt()
    d2 = rm.evaluate_entry(_sig(), _ctx(), bars, now=MID_SESSION)
    assert d2.approved, d2.reason


def test_legacy_persisted_halt_does_not_resurrect():
    rm = _rm()
    rm.restore_risk_state({"hard_halted": True, "hard_halt_reason": "drawdown"})
    assert not rm.hard_halted and not rm.manual_kill_switch


def test_some_strategies_eligible_all_regular_hours():
    from app.strategies import REGISTRY  # noqa: F401  (populates registry)
    from app.strategies.base import REGISTRY as reg
    preset = json.loads(
        (Path(__file__).parents[1] / "app/presets/active_settings.json").read_text())
    assert preset["mode"] == "paper"
    enabled = [k for k, v in preset["strategies"].items() if v["enabled"]]
    assert len(enabled) == 10
    for t in (time(9, 31), time(12, 0), time(15, 50)):
        eligible = []
        for name in enabled:
            strat = reg[name](params=preset["strategies"][name].get("params", {}))
            if strat.entry_window_ok(t):
                eligible.append(name)
        assert eligible, f"no strategy eligible at {t}"


def test_overnight_shadow_records_strong_winners_and_scores_next_day():
    """EOD flatten stays; strong winners are shadow-scored overnight only."""
    from datetime import date

    from app.core.overnight_shadow import OvernightShadowTracker

    tracker = OvernightShadowTracker()
    winner = Position(symbol="NVDA", qty=50, avg_entry_price=100.0,
                      market_price=104.0, stop_loss=98.0, initial_risk=2.0,
                      strategy="momentum")  # +2R at EOD
    weak = Position(symbol="AMD", qty=50, avg_entry_price=100.0,
                    market_price=100.5, stop_loss=98.0, initial_risk=2.0,
                    strategy="orb")  # +0.25R: not a candidate
    short_winner = Position(symbol="TSLA", qty=-20, avg_entry_price=200.0,
                            market_price=194.0, stop_loss=203.0,
                            initial_risk=3.0, strategy="bear_momentum")  # +2R
    rows = tracker.record_eod([winner, weak, short_winner],
                              date(2026, 12, 11), now=MID_SESSION,
                              peak_r_by_symbol={"NVDA": 2.4})
    assert {r["symbol"] for r in rows} == {"NVDA", "TSLA"}
    # Same-session observation must not score (that would be intraday).
    assert tracker.observe("NVDA", 110.0, date(2026, 12, 11)) == []
    # Next session: gap up scores incremental R vs EOD flatten price.
    tracker.observe("NVDA", 106.0, date(2026, 12, 14))
    tracker.observe("NVDA", 103.0, date(2026, 12, 14))
    tracker.observe("TSLA", 197.0, date(2026, 12, 14))  # adverse for short
    summary = tracker.summary()
    assert summary["scored"] == 2
    nvda = next(r for r in tracker.candidates if r["symbol"] == "NVDA")
    assert nvda["next_open_r"] == pytest.approx(1.0)   # (106-104)/2
    assert nvda["next_day_r"] == pytest.approx(-0.5)   # (103-104)/2
    assert nvda["overnight_mfe_r"] == pytest.approx(1.0)
    assert nvda["overnight_mae_r"] == pytest.approx(-0.5)
    # Persistence round-trip + finalize into resolved.
    clone = OvernightShadowTracker()
    clone.load_state(tracker.to_state())
    assert len(clone.candidates) == 2
    tracker.finalize_before(date(2026, 12, 15))
    assert tracker.summary()["open_candidates"] == 0
    assert tracker.summary()["scored"] == 2
