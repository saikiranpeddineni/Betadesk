"""Consolidated loss fix + runner maximization (2026-12-11).

Mechanisms: stale-payload geometry clamps, faster expectancy learning,
stronger drawdown appetite response, reversion dollar-risk cap, proven
runners not decay-killed / banked in thirds / widening trail / no 5R
full exit.
"""
from datetime import datetime, time
from zoneinfo import ZoneInfo

from app.core.expectancy import ExpectancyTracker
from app.core.peak import harvest_action
from app.strategies.bb_squeeze import BollingerBandSqueeze
from app.strategies.reversal import VwapReversion
from app.strategies.trend_pullback import TrendPullback

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 11, 11, 0, tzinfo=ET)


def test_stale_payload_geometry_clamped():
    bb = BollingerBandSqueeze({"reward_risk": 3.0, "atr_stop_mult": 3.0})
    assert bb.params["reward_risk"] == 2.0
    assert bb.params["atr_stop_mult"] == 2.0
    tr = TrendPullback({"reward_risk": 3.0, "max_stop_atr": 3.0})
    assert tr.params["reward_risk"] == 1.6
    assert tr.params["max_stop_atr"] == 1.25
    vw = VwapReversion({"atr_stop_mult": 1.5, "min_target_atr": 0.5,
                                "min_reward_risk": 0.8})
    assert vw.params["atr_stop_mult"] == 1.0
    assert vw.params["min_target_atr"] == 1.4
    assert vw.params["min_reward_risk"] == 1.4


def test_expectancy_responds_faster_and_recovers():
    t = ExpectancyTracker()
    before = t.multiplier("bb_squeeze", True, time(11, 0), weekday=3, now=NOW)
    for _ in range(30):
        t.record("bb_squeeze", True, -0.4, entry_at=NOW, now=NOW, recorded_at=NOW)
    after = t.multiplier("bb_squeeze", True, time(11, 0), weekday=3, now=NOW)
    assert after < before - 0.25  # 30 losing episodes materially shrink size
    assert after >= 0.35          # exploration floor: never banned
    for _ in range(60):
        t.record("bb_squeeze", True, 0.5, entry_at=NOW, now=NOW, recorded_at=NOW)
    recovered = t.multiplier("bb_squeeze", True, time(11, 0), weekday=3, now=NOW)
    assert recovered > after + 0.3  # recovery path exists


def test_winner_scales_up_and_runner_tail_counts():
    t = ExpectancyTracker()
    for _ in range(30):
        t.record("orb", False, 0.6, entry_at=NOW, now=NOW, recorded_at=NOW)
    assert t.multiplier("orb", False, time(11, 0), weekday=3, now=NOW) > 1.35
    t2 = ExpectancyTracker()
    t2.record("orb", True, 10.0, entry_at=NOW, now=NOW, recorded_at=NOW)
    bucket = t2.buckets["orb|L"]
    assert bucket.sum_r == 5.0  # 10R episode evidence clamped at 5R, not 3R


def test_proven_runner_not_decay_killed():
    # Peak 3R, still +2R, decay maxed: ride, do not bank/exit.
    assert harvest_action(2.0, 3.0, 1.0, 60) is None
    # Deep giveback to half peak + total decay: bank a tranche only.
    assert harvest_action(1.5, 3.0, 1.0, 60) == "harvest_tranche"
    # Sub-2R behaviour unchanged.
    assert harvest_action(0.4, 0.5, 0.8, 30) == "harvest_tranche"
    assert harvest_action(-0.4, 0.1, 0.8, 30) == "exit"


def test_appetite_drawdown_response():
    from app.config import RiskConfig
    from app.risk.manager import RiskManager
    from app.risk.manager import AccountContext
    from app.core.clock import MarketClock
    rm = RiskManager(RiskConfig(max_daily_loss_pct=4.0, max_drawdown_pct=25.0,
                                risk_appetite_floor=0.30),
                     MarketClock(always_open=True))
    ctx = AccountContext(equity=92000.0, cash=92000.0, buying_power=184000.0,
                         positions=[], day_pnl=-500.0,
                         session_start_equity=100000.0, peak_equity=100000.0,
                         session_peak_equity=100000.0, day_trades_today=0,
                         is_paper=True)
    appetite, reasons = rm.appetite_breakdown(ctx, None, NOW)
    # 8% DD + 0.5% day loss: old formula ~0.72x, new must be <=0.45x
    # but floored >0 (no halt).
    assert 0.30 <= appetite <= 0.45, (appetite, reasons)
