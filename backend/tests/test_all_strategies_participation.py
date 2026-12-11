"""All-10-strategies participation tests (2026-12-11).

None disabled/starved: allocation floor, ORB crowding soft cap that yields
when peers idle, expectancy conflict resolution, suppressed shadow logging,
participation telemetry/starvation warnings, all-10 preset, geometry gates.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

from app.core.domain import Regime, Signal, SignalAction
from app.core.participation import (
    ALLOCATION_FLOOR, STRATEGY_NAMES, ParticipationTracker, ShadowBook,
    allocation_multiplier, geometry_ok, tunable_param_bounds,
)
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from app.strategies import REGISTRY, create_strategies
from app.strategies.pipeline import SignalPipeline
from tests.conftest import MID_SESSION, make_bars


def _ctx(day_trades=0):
    return AccountContext(equity=100_000.0, cash=100_000.0, positions=[],
                          day_pnl=0.0, session_start_equity=100_000.0,
                          peak_equity=100_000.0, day_trades_today=day_trades,
                          is_paper=True)


def _sig(strategy="orb", price=100.0, stop=98.0, target=105.0, conf=0.7,
         action=SignalAction.ENTER_LONG, symbol="AAPL"):
    return Signal(symbol=symbol, action=action, confidence=conf,
                  strategy=strategy, reason="test", price=price,
                  stop_loss=stop, take_profit=target)


# ---- preset / registry ----

def test_all_10_strategies_registered_and_enabled_in_preset():
    assert set(STRATEGY_NAMES) <= set(REGISTRY) and len(STRATEGY_NAMES) == 10  # master pullback_rearm registered but disabled_by_default, not in preset
    preset = json.loads((Path(__file__).parent.parent / "app" / "presets"
                         / "active_settings.json").read_text())
    assert set(preset["strategies"]) == set(STRATEGY_NAMES)
    assert all(c["enabled"] for c in preset["strategies"].values())
    # Weak strategies carry fixed params, not a disable flag. Mean-reversion
    # geometry is 1.5R by design (scale-out-first; the old >=2.5R target
    # forced winners to round-trip), with RSI2 banking half at RSI 70/+0.5R.
    assert preset["strategies"]["vwap_reversion"]["params"]["min_target_atr"] >= 1.5
    rsi2 = preset["strategies"]["rsi2_reversion"]["params"]
    assert rsi2["reward_risk"] == 1.5
    assert rsi2["rsi2_exit"] == 70.0 and rsi2["rsi2_profit_r"] == 0.5
    assert rsi2["scale_out_half"] is True
    assert rsi2["atr_stop_mult"] == 1.25 and rsi2["min_stop_pct"] == 0.0035
    bb = preset["strategies"]["bb_squeeze"]["params"]
    assert bb["short_vol_z_min"] >= 1.5
    assert bb["reward_risk"] == 1.5 and bb["min_profit_pct"] == 0.0
    news = preset["strategies"]["news_breakout"]["params"]
    assert news["min_gap_pct"] == 3.0 and news["min_vol_z"] == 3.0
    # Defaults also enable all 10 (no preset -> nobody starved), and
    # momentum's entry delay is its own explicit 15m default, not inherited
    # from the post-entry incubation shield.
    defaults = {s.name: s for s in create_strategies()}
    assert all(defaults[n].enabled for n in STRATEGY_NAMES)
    assert defaults["momentum"].params["entry_delay_minutes"] == 15.0


def test_tunable_param_registry_covers_all_10():
    bounds = tunable_param_bounds()
    assert set(bounds) == set(STRATEGY_NAMES)
    for params in bounds.values():
        for b in params.values():
            assert b["min"] < b["max"] and b["step"] > 0


# ---- allocation floor / bandit ----

def test_allocation_floor_never_zero_and_scales_with_expectancy():
    assert allocation_multiplier(0.1, 0.5) == ALLOCATION_FLOOR  # toxic -> probe
    assert allocation_multiplier(0.45, 0.8, submitted_today=5,
                                 total_submitted_today=50) >= ALLOCATION_FLOOR
    proven = allocation_multiplier(1.4, 1.1, submitted_today=2,
                                   total_submitted_today=20)
    weak = allocation_multiplier(0.6, 1.1, submitted_today=2,
                                 total_submitted_today=20)
    assert proven > weak > 0
    # Probe bonus: under-participating strategy sizes above a dominant one.
    probe = allocation_multiplier(1.0, 1.0, submitted_today=0,
                                  total_submitted_today=30)
    dominant = allocation_multiplier(1.0, 1.0, submitted_today=15,
                                     total_submitted_today=30)
    assert probe > dominant


def test_learned_multiplier_respects_floor_for_worst_bucket(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    bars = enrich(make_bars(120, price=100.0))
    from datetime import time
    mult = rm.learned_quality_multiplier(_sig("orb"), bars, time(9, 35),
                                         weekday=0, now=MID_SESSION)
    assert ALLOCATION_FLOOR <= mult <= 1.6


# ---- ORB crowding soft cap ----

def test_orb_crowding_yields_to_active_peers_but_not_idle(risk_config, open_clock):
    risk_config.max_daily_trades = 60
    risk_config.max_open_positions = 12
    rm = RiskManager(risk_config, open_clock)
    bars = enrich(make_bars(120, price=100.0))
    price = float(bars["close"].iloc[-1])
    rm.participation.note_session(date(2026, 1, 6))
    # ORB already submitted past soft cap (35% of 60 = 21).
    rm.participation.submitted_today["orb"] = 25
    # Share selection (2026-12-11): beyond the soft cap a dominant
    # strategy's marginal setups are selected out (shadow-scored)
    # whether or not peers are idle -- "peers filled probes" used to
    # switch the cap off and one strategy took ~60% of daily trades.
    d = rm.evaluate_entry(_sig("orb", price, price - 2, price + 5),
                          _ctx(day_trades=25), bars, now=MID_SESSION)
    assert not d.approved and "share" in d.reason
    # Exceptional quality still trades past the cap (no halt/ban).
    rm.learned_quality_multiplier = lambda *a, **k: 1.2
    d2 = rm.evaluate_entry(_sig("orb", price, price - 2, price + 5, symbol="MSFT"),
                           _ctx(day_trades=26), bars, now=MID_SESSION)
    assert d2.approved, d2.reason
    del rm.learned_quality_multiplier
    rm.participation.note_signal("rsi2_reversion")
    rm.participation.note_signal("trend_pullback")
    # ...while the under-participating peer itself gets its probe trade.
    d3 = rm.evaluate_entry(_sig("rsi2_reversion", price, price - 2, price + 5,
                                symbol="NVDA"),
                           _ctx(day_trades=26), bars, now=MID_SESSION)
    assert d3.approved, d3.reason


# ---- geometry gates ----

def test_weak_strategy_geometry_gate():
    # Mean-reversion floor is 1.4R (not the old 1.8R): sub-floor geometry
    # still fails the gate (and derisks in the risk manager, below), while
    # the intended 1.5R scale-out geometry passes without a fabricated
    # far target.
    ok, rr, req = geometry_ok("rsi2_reversion", 100.0, 98.0, 102.0)  # 1.0R
    assert not ok and rr == 1.0 and req == 1.4
    ok, rr, _ = geometry_ok("rsi2_reversion", 100.0, 98.0, 102.78)   # 1.39R
    assert not ok and abs(rr - 1.39) < 1e-9
    ok, rr, _ = geometry_ok("rsi2_reversion", 100.0, 98.0, 103.0)    # 1.5R
    assert ok and rr == 1.5
    ok, _, _ = geometry_ok("vwap_reversion", 100.0, 99.0, 100.5)      # 0.5R
    assert not ok
    ok, rr, _ = geometry_ok("bear_momentum", 100.0, 102.0, None)      # runner
    assert ok and rr is None


def test_geometry_gate_derisks_in_risk_manager(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    bars = enrich(make_bars(120, price=100.0))
    price = float(bars["close"].iloc[-1])
    bad = _sig("trend_pullback", price, price - 2, price + 2)   # 1.0R < 1.4 floor
    d = rm.evaluate_entry(bad, _ctx(), bars, now=MID_SESSION)
    assert d.approved and d.order.qty >= 1  # sub-floor geometry derisks, not blocks
    good = _sig("trend_pullback", price, price - 2, price + 5, symbol="MSFT")
    good_d = rm.evaluate_entry(good, _ctx(), bars, now=MID_SESSION)
    assert good_d.approved and good_d.order.qty > d.order.qty


# ---- conflict resolution + shadow ----

class _Model:
    def score_action(self, features, action):
        return 0.9


def test_conflict_resolution_uses_expectancy_not_raw_confidence():
    bars = enrich(make_bars(120, price=100.0))
    price = float(bars["close"].iloc[-1])
    # ORB long: higher confidence, toxic expectancy. News: lower conf, proven.
    orb = _sig("orb", price, price - 2, price + 5, conf=0.85)
    news = _sig("news_breakout", price, price - 2, price + 5, conf=0.65)
    exp = {"orb": 0.45, "news_breakout": 1.4}
    tracker = ParticipationTracker()
    pipe = SignalPipeline(_Model(), ml_threshold=0.0,
                          expectancy_fn=lambda s, df: exp[s.strategy],
                          participation=tracker)
    accepted, rejected = pipe.process("AAPL", bars, [orb, news], Regime.TREND_UP)
    assert [s.strategy for s in accepted] == ["news_breakout"]
    assert rejected and rejected[0][0].strategy == "orb"
    assert "lost conflict" in rejected[0][1]
    # Suppressed signal shadow-logged + counted, not silently dropped.
    assert pipe.shadow_book.summary()["suppressed_total"] == 1
    assert tracker.counters["orb"].suppressed == 1
    assert tracker.counters["orb"].gate_rejections.get("conflict") == 1


def test_shadow_book_resolves_virtual_outcome():
    resolved = []
    book = ShadowBook(on_resolve=lambda s, is_long, r: resolved.append((s, r)))
    book.record(_sig("bb_squeeze", 100.0, 98.0, 105.0), "orb", "lost conflict")
    assert book.update("AAPL", 101.0) == []          # still open
    out = book.update("AAPL", 105.0)                 # target hit: +2.5R
    assert out and out[0]["shadow_r"] == 2.45  # net of ~10bps shadow cost
    assert resolved == [("bb_squeeze", 2.45)]
    book.expire_eod()  # new session: daily shadow dedupe resets
    book.record(_sig("bb_squeeze", 100.0, 98.0, 105.0), "orb", "lost conflict")
    out = book.update("AAPL", 97.0)                  # stop hit: -1R
    assert out[0]["shadow_r"] == -1.55  # gap-through fill at observed price, net of shadow cost


# ---- participation telemetry / starvation ----

def test_participation_metrics_and_starvation_warning():
    tr = ParticipationTracker()
    base = date(2026, 1, 5)
    for i in range(4):
        tr.note_session(base + timedelta(days=i))
        tr.note_signal("rsi2_reversion")
        tr.note_gate_rejection("rsi2_reversion", "geometry: reward:risk low")
    tr.note_signal("orb")
    tr.note_submitted("orb", session=base + timedelta(days=3))
    tr.note_filled("orb")
    tr.note_closed("orb", 120.0, 0.8)
    summary = tr.summary(list(STRATEGY_NAMES))
    assert summary["strategies"]["orb"]["pnl"] == 120.0
    assert summary["strategies"]["orb"]["expectancy_r"] == 0.8
    warnings = {w["strategy"]: w for w in summary["starvation_warnings"]}
    assert "rsi2_reversion" in warnings
    assert warnings["rsi2_reversion"]["sessions_without_trade"] >= 3
    assert warnings["rsi2_reversion"]["top_gate_rejections"]["geometry"] == 4
    assert "orb" not in warnings
    # Persistence roundtrip.
    tr2 = ParticipationTracker()
    tr2.load_state(tr.to_state())
    assert tr2.summary(list(STRATEGY_NAMES))["strategies"]["orb"]["submitted"] == 1


def test_risk_status_exposes_participation(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    status = rm.status()
    assert set(status["participation"]["strategies"]) == set(STRATEGY_NAMES)
    assert set(status["tunable_params"]) == set(STRATEGY_NAMES)
    assert status["participation"]["allocation"]["floor"] == ALLOCATION_FLOOR
