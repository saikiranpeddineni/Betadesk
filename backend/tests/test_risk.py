"""Risk manager rule and sizing tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.core.domain import Position, Signal, SignalAction, TradeRecord
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars


def ctx(equity=100_000.0, positions=None, day_pnl=0.0, start_eq=100_000.0, peak=100_000.0,
        day_trades=0, is_paper=True, cash=None) -> AccountContext:
    return AccountContext(
        equity=equity,
        cash=cash if cash is not None else equity,
        positions=positions or [],
        day_pnl=day_pnl,
        session_start_equity=start_eq,
        peak_equity=peak,
        day_trades_today=day_trades,
        is_paper=is_paper,
    )


def long_signal(symbol="AAPL", price=None, stop=None) -> Signal:
    return Signal(
        symbol=symbol,
        action=SignalAction.ENTER_LONG,
        confidence=0.7,
        strategy="test",
        reason="unit test",
        price=price,
        stop_loss=stop,
    )


@pytest.fixture
def bars():
    return enrich(make_bars(120, price=100.0))


@pytest.fixture
def rm(risk_config, open_clock) -> RiskManager:
    return RiskManager(risk_config, open_clock)


def test_position_sizing_from_stop_distance(rm: RiskManager, bars):
    price = float(bars["close"].iloc[-1])
    stop = price - 2.0
    decision = rm.evaluate_entry(long_signal(price=price, stop=stop), ctx(), bars, now=MID_SESSION)
    assert decision.approved, decision.reason
    notional_cap = int(100_000 * rm.config.max_position_pct / 100.0 / price)
    # Adaptive quality sizing (2026-12-11): base 1% risk scaled by quality.
    from datetime import time as _time
    quality = rm.learned_quality_multiplier(long_signal(price=price, stop=stop), bars, _time(10, 30), weekday=MID_SESSION.weekday(), now=MID_SESSION)
    assert decision.order.qty == min(int(1000 * quality * 0.85 / 2.0), notional_cap)  # 0.85 no-target runner derisk
    assert decision.order.stop_loss == pytest.approx(stop, abs=0.01)
    assert decision.order.take_profit > price


def test_size_capped_by_max_position_pct(rm: RiskManager, bars):
    price = float(bars["close"].iloc[-1])
    # =============================================================================
    # [MODIFIED 2026-10-14]: Align Stop with P0-1 0.60% Minimum Floor
    # ORIGINAL INTENT: stop = price - 0.10 (0.10%) was used to test position size capping.
    # REASON FOR CHANGE: P0-1 strictly rejects sub-floor stops (<0.60%). A 0.70 stop (~0.71%)
    # is floor-compliant while still requiring 1,428 shares ($140k), testing max_position_pct cap.
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # stop = price - 0.10  # tiny stop would imply a giant position
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    stop = price - 0.70  # tight stop (0.71% > 0.60% floor) implies 1,428 shares on $1k risk, capped by max_position_pct
    # =============================================================================
    decision = rm.evaluate_entry(long_signal(price=price, stop=stop), ctx(), bars, now=MID_SESSION)
    assert decision.approved
    assert decision.order.qty * price <= 100_000 * 0.5 + price  # max_position_pct=50


def test_stop_synthesized_from_atr(rm: RiskManager, bars):
    decision = rm.evaluate_entry(long_signal(), ctx(), bars, now=MID_SESSION)
    assert decision.approved
    assert decision.order.stop_loss is not None
    assert decision.order.stop_loss < float(bars["close"].iloc[-1])


def test_rejects_duplicate_symbol(rm: RiskManager, bars):
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100, market_price=100)
    decision = rm.evaluate_entry(long_signal(), ctx(positions=[pos]), bars, now=MID_SESSION)
    assert not decision.approved
    assert "already open" in decision.reason


def test_max_positions_soft_cap_derisks_top_setup(rm: RiskManager, bars):
    # No-halt: nominal position cap derisks instead of rejecting.
    positions = [
        Position(symbol="MSFT", qty=10, avg_entry_price=100, market_price=100),
        Position(symbol="NVDA", qty=10, avg_entry_price=100, market_price=100),
    ]
    baseline = rm.evaluate_entry(long_signal(), ctx(), bars, now=MID_SESSION)
    decision = rm.evaluate_entry(long_signal(), ctx(positions=positions), bars, now=MID_SESSION)
    assert decision.approved, decision.reason
    assert decision.order.qty < baseline.order.qty


def test_late_session_derisks_not_blocks(risk_config, real_clock, bars):
    # No-halt: former no-entry window is a late-session derisk prior.
    risk_config.max_bar_age_minutes = 0.0
    rm = RiskManager(risk_config, real_clock)
    late = datetime(2026, 1, 6, 20, 45, tzinfo=UTC)  # 15:45 ET
    decision = rm.evaluate_entry(long_signal(), ctx(), bars, now=late)
    assert decision.approved, decision.reason
    assert rm.risk_appetite(ctx(), long_signal(), late) < 1.0


# =============================================================================
# [MODIFIED 2026-11-06]: Disable test_daily_loss_halt_trips_and_blocks
# ORIGINAL INTENT: Verified check_halts tripped "daily" halt on daily loss breach.
# REASON FOR CHANGE: User directive ("remove this code fully, i dont need this halt").
# SAFE ROLLBACK: Previous test preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def test_daily_loss_halt_trips_and_blocks(rm: RiskManager, bars):
#     halted = rm.check_halts(ctx(equity=97_900, day_pnl=-2_100), now=MID_SESSION)
#     assert halted == "daily"
#     decision = rm.evaluate_entry(long_signal(), ctx(), bars, now=MID_SESSION)
#     assert not decision.approved and "daily" in decision.reason
#     # New session clears it
#     rm.roll_session(datetime(2026, 1, 7).date())
#     assert not rm.daily_halted
# -----------------------------------------------------------------------------
# [NEW CODE]: (Disabled per user directive)
# =============================================================================


def test_max_drawdown_derisks_never_kill_switch(rm: RiskManager, bars):
    # No-halt: drawdown beyond the old kill switch only derisks.
    assert rm.check_halts(ctx(equity=89_000, peak=100_000), now=MID_SESSION) is None
    assert not rm.hard_halted
    decision = rm.evaluate_entry(
        long_signal(), ctx(equity=89_000, peak=100_000), bars, now=MID_SESSION)
    assert decision.approved, decision.reason


def test_consecutive_loss_cooldown(rm: RiskManager, bars):
    now = MID_SESSION
    losing = TradeRecord(
        symbol="AAPL", side="long", qty=10, entry_price=100, exit_price=99,
        entry_at=now, exit_at=now, pnl=-10.0, pnl_pct=-1.0, strategy="test",
    )
    rm.on_trade_closed(losing, now=now)
    assert not rm.in_cooldown(now)
    rm.on_trade_closed(losing.model_copy(update={"id": "loss-2"}), now=now)  # limit = 2
    assert rm.in_cooldown(now)
    decision = rm.evaluate_entry(long_signal(), ctx(), bars, now=now)
    assert decision.approved, decision.reason  # cooldown derisks, never pauses
    assert not rm.in_cooldown(now + timedelta(minutes=31))
    winner = losing.model_copy(update={"pnl": 50.0, "id": "win-1"})
    rm.cooldown_until = None
    rm.on_trade_closed(winner, now=now)
    assert rm.consecutive_losses == 0


def test_pdt_blocks_small_live_account(rm: RiskManager, bars):
    live_ctx = ctx(equity=20_000, cash=20_000, day_trades=3, is_paper=False)
    decision = rm.evaluate_entry(long_signal(), live_ctx, bars, now=MID_SESSION)
    assert not decision.approved and "PDT" in decision.reason
    paper_ctx = ctx(equity=20_000, cash=20_000, day_trades=3, is_paper=True)
    decision = rm.evaluate_entry(long_signal(), paper_ctx, bars, now=MID_SESSION)
    assert decision.approved  # paper only warns


def test_rejects_illiquid_and_penny(rm: RiskManager, risk_config, bars):
    risk_config.min_price = 500.0
    decision = rm.evaluate_entry(long_signal(), ctx(), bars, now=MID_SESSION)
    assert not decision.approved and "below minimum" in decision.reason


def test_max_stop_pct_clamping(bars, open_clock):
    from app.config import RiskConfig
    cfg = RiskConfig(max_stop_pct=1.8)
    rm = RiskManager(cfg, open_clock)
    price = 100.0
    stop = 95.0  # 5% stop
    decision = rm.evaluate_entry(long_signal(price=price, stop=stop), ctx(), bars, now=MID_SESSION)
    assert decision.approved
    # Clamped to 1.8% floor: 100.0 * (1 - 0.018) = 98.20
    assert decision.order.stop_loss == pytest.approx(98.20, abs=0.01)


def test_derisks_ultra_high_priced_stocks(bars, open_clock):
    from app.config import RiskConfig
    cfg = RiskConfig(max_price=600.0)
    rm = RiskManager(cfg, open_clock)
    # SNDK priced at $1,400 should be rejected by max_price ceiling
    decision = rm.evaluate_entry(long_signal(symbol="SNDK", price=1400.0, stop=1350.0), ctx(), bars, now=MID_SESSION)
    assert decision.approved and decision.order.qty >= 1  # ceiling derisks, not rejects
    # Normal stock like NVDA at $220 should be accepted
    decision_ok = rm.evaluate_entry(long_signal(symbol="NVDA", price=220.0, stop=215.0), ctx(), bars, now=MID_SESSION)
    assert decision_ok.approved


def test_orb_excluded_symbols_gate(bars, open_clock):
    from app.config import RiskConfig
    cfg = RiskConfig(orb_excluded_symbols=["NVDA", "AAPL", "MSFT", "GOOGL"])
    rm = RiskManager(cfg, open_clock)

    # 1. ORB on NVDA derisks (options-pinned), still trades floored
    sig_orb_nvda = long_signal(symbol="NVDA", price=120.0, stop=118.0)
    sig_orb_nvda.strategy = "orb"
    decision = rm.evaluate_entry(sig_orb_nvda, ctx(), bars, now=MID_SESSION)
    assert decision.approved and decision.order.qty >= 1

    # 2. Trend Pullback on NVDA should be approved!
    sig_pullback_nvda = long_signal(symbol="NVDA", price=120.0, stop=118.0)
    sig_pullback_nvda.strategy = "trend_pullback"
    decision_pullback = rm.evaluate_entry(sig_pullback_nvda, ctx(), bars, now=MID_SESSION)
    assert decision_pullback.approved

    # 3. ORB on TSLA (not excluded) should be approved!
    sig_orb_tsla = long_signal(symbol="TSLA", price=250.0, stop=245.0)
    sig_orb_tsla.strategy = "orb"
    decision_tsla = rm.evaluate_entry(sig_orb_tsla, ctx(), bars, now=MID_SESSION)
    assert decision_tsla.approved





# =============================================================================
# [ADDED 2026-10-23]: Regression Tests for Session-Isolated Risk State Persistence
# ORIGINAL INTENT: Verify that risk state checkpoints survive intraday restarts but
# do NOT leak multi-day loss streaks (e.g. F, INTC, SMCI) across session boundaries.
# =============================================================================

def test_risk_state_session_isolation(open_clock):
    """Verify that restore_risk_state isolates session-scoped streaks across session dates."""
    from app.config import RiskConfig
    cfg = RiskConfig()
    rm = RiskManager(cfg, open_clock)

    today = open_clock.session_date()
    yesterday = today - timedelta(days=1)

    # 1. State saved yesterday with a 2-loss streak on F
    stale_state = {
        "session_date": yesterday.isoformat(),
        "consecutive_losses": 2,
        "strategy_consecutive_losses": {"orb": 2},
        "symbol_loss_streaks": {"F": 2, "INTC": 2},
        "live_mover_symbols": ["F", "INTC"],
        "session_peak_pnl": -300.0,
        "symbol_cooldowns": {"F": (datetime.now(UTC) - timedelta(hours=5)).isoformat()},
        "hard_halted": False,
        "pdt_warned": True,
    }

    # Restoring stale state with current session = today
    rm.restore_risk_state(stale_state, current_session_date=today)

    # Session-scoped streaks and loss counters must NOT be restored
    assert rm.symbol_loss_streaks.get("F", 0) == 0
    assert rm.symbol_loss_streaks.get("INTC", 0) == 0
    assert rm.consecutive_losses == 0
    assert rm.strategy_consecutive_losses == {}
    assert rm.live_mover_symbols == set()
    assert rm.symbol_cooldowns == {}  # Expired cooldown dropped
    # Persistent flags survive
    assert rm._pdt_warned is True

    # 2. State saved today (same session)
    fresh_state = {
        "session_date": today.isoformat(),
        "consecutive_losses": 1,
        "strategy_consecutive_losses": {"orb": 1},
        "symbol_loss_streaks": {"TSLA": 1},
        "live_mover_symbols": ["TSLA"],
        "session_peak_pnl": 150.0,
        "symbol_cooldowns": {"TSLA": (datetime.now(UTC) + timedelta(minutes=30)).isoformat()},
        "hard_halted": False,
        "pdt_warned": False,
    }

    rm.restore_risk_state(fresh_state, current_session_date=today)
    assert rm.symbol_loss_streaks.get("TSLA") == 1
    assert rm.consecutive_losses == 1
    assert rm.strategy_consecutive_losses == {"orb": 1}
    assert "TSLA" in rm.live_mover_symbols
    assert "TSLA" in rm.symbol_cooldowns

    # 3. get_risk_state includes session_date
    snap = rm.get_risk_state()
    assert snap.get("session_date") == today.isoformat()
