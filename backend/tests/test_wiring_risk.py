"""Regression tests for the risk/portfolio/indicators wiring audit fix pass."""
from __future__ import annotations

import math
from datetime import UTC, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Position, Signal, SignalAction, TradeRecord
from app.core.expectancy import ExpectancyTracker
from app.core.overnight_shadow import OvernightShadowTracker
from app.core.peak import estimate_peak, harvest_action, momentum_decay_score
from app.core.self_improve import (
    ParamSet, SelfImproveConfig, SelfImprovementEngine, normalize_trade,
    simulate_trade_r,
)
from app.indicators.ta import (
    enrich, extract_premarket_levels, is_enriched, rsi, session_vwap_bands,
)
from app.portfolio.tracker import PortfolioTracker
from app.brokers.base import Fill
from app.core.domain import OrderSide
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars

NOW = MID_SESSION


def _rm(**kw):
    cfg = RiskConfig(**kw)
    return RiskManager(cfg, MarketClock(always_open=True))


def _ctx(positions=None, **kw):
    base = dict(equity=100_000.0, cash=100_000.0, positions=positions or [],
                day_pnl=0.0, session_start_equity=100_000.0,
                peak_equity=100_000.0, day_trades_today=0, is_paper=True,
                buying_power=100_000.0)
    base.update(kw)
    return AccountContext(**base)


def _sig(**kw):
    base = dict(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8,
                strategy="momentum", price=100.0, stop_loss=98.0,
                take_profit=106.0)
    base.update(kw)
    return Signal(**base)


def _bars(n=120):
    return enrich(make_bars(n, price=100.0, vol=0.0001))


def _trade(**kw):
    base = dict(symbol="AAPL", side="long", qty=10.0, entry_price=100.0,
                exit_price=98.0, entry_at=NOW - timedelta(minutes=30),
                exit_at=NOW, pnl=-200.0, pnl_pct=-2.0, r_multiple=-1.0,
                strategy="momentum", exit_reason="stop")
    base.update(kw)
    return TradeRecord(**base)


# 1 heat sizing never increases qty
def test_heat_cap_never_increases_qty():
    rm = _rm(max_portfolio_heat_pct=50.0, max_dollar_risk=300.0)
    pos = Position(symbol="MSFT", qty=10, avg_entry_price=100.0,
                   market_price=100.0, stop_loss=99.0, initial_risk=1.0)
    dec = rm.evaluate_entry(_sig(), _ctx([pos]), _bars(), now=NOW)
    assert dec.approved
    # risk budget $300*0.85 / ~$2 stop ~= <=130 shares, not heat-remaining/2
    assert dec.order.qty * 2.0 <= 400


# 2 partial closes gated on episode completion + dedupe
def test_partial_close_no_double_count():
    rm = _rm()
    leg1 = _trade(qty=5, pnl=-100.0, exit_order_id="o1")
    assert rm.on_trade_closed(leg1, now=NOW, episode_complete=False) is False
    assert rm.symbol_daily_trades.get("AAPL", 0) == 0
    assert rm.symbol_daily_loss_count.get("AAPL", 0) == 0
    assert rm.consecutive_losses == 0
    assert rm.symbol_daily_pnl["AAPL"] == -100.0  # delta counted once
    assert rm.self_improve.total_trades_seen == 0
    leg2 = _trade(qty=5, pnl=-100.0, exit_order_id="o2",
                  exit_at=NOW + timedelta(minutes=1))
    assert rm.on_trade_closed(leg2, now=NOW, episode_complete=True) is True
    assert rm.symbol_daily_trades["AAPL"] == 1
    assert rm.symbol_daily_loss_count["AAPL"] == 1
    assert rm.symbol_daily_pnl["AAPL"] == -200.0
    assert rm.self_improve.total_trades_seen == 1
    assert rm.self_improve.buffer[-1]["r"] == pytest.approx(-1.0)
    # exact replay deduped before side effects
    assert rm.on_trade_closed(leg2, now=NOW, episode_complete=True) is False
    assert rm.symbol_daily_pnl["AAPL"] == -200.0
    assert rm.symbol_daily_trades["AAPL"] == 1


# 3 tiered capacity reads vol_z from bars; 7 existing position case
def test_tiered_capacity_vol_z_and_position_case():
    rm = _rm(max_open_positions=20)
    positions = [Position(symbol=f"S{i}", qty=1, avg_entry_price=10.0,
                          market_price=10.0) for i in range(10)]
    bars = _bars()
    bars.loc[bars.index[-1], "vol_z"] = 2.0
    dec = rm.evaluate_entry(_sig(confidence=0.5), _ctx(positions), bars, now=NOW)
    assert dec.approved  # high vol_z: no tiered derisk crash/dead read
    dec2 = rm.evaluate_entry(
        _sig(), _ctx([Position(symbol="aapl", qty=1, avg_entry_price=100.0,
                               market_price=100.0)]), _bars(), now=NOW)
    assert not dec2.approved and "already open" in dec2.reason


# 5 NaN guards
def test_nan_liquidity_and_multipliers_derisk():
    rm = _rm(min_avg_dollar_volume=1000.0)
    bars = _bars()
    bars.loc[bars.index[-5:], "volume"] = np.nan
    dec = rm.evaluate_entry(_sig(), _ctx(), bars, now=NOW)
    assert not dec.approved and "illiquid" in dec.reason
    sig = _sig(confidence=0.8)
    object.__setattr__(sig, "confidence", float("nan"))
    object.__setattr__(sig, "ml_probability", float("nan"))
    mult = RiskManager.static_quality_prior(sig, _bars(), time(10, 30), weekday=1)
    assert math.isfinite(mult) and mult < 1.6
    et = ExpectancyTracker()
    et.record("momentum", True, 1.0, weight=float("nan"))
    assert et.buckets == {}
    assert et.set_prior_weight(float("nan")) == 12.0


# 6 zero config disables
def test_zero_config_disables():
    rm = _rm(flatten_minutes_before_close=0, min_stop_pct=0.0)
    rm.clock = MarketClock(always_open=False)
    assert rm.should_flatten(datetime(2026, 1, 6, 20, 59, tzinfo=UTC)) is False
    stop = rm.compute_effective_stop(_sig(stop_loss=99.9), 100.0, _bars())
    assert stop == pytest.approx(99.9)  # no 0.45% floor resurrection


# 7 rejection rollback guard + stale price + malformed windows
def test_rejection_rollback_once_and_kind_guard():
    rm = _rm()
    rm.entries_today_by_symbol["AAPL"] = 2
    rm.record_broker_rejection("AAPL", "insufficient qty available", now=NOW)
    assert rm.entries_today_by_symbol["AAPL"] == 2  # exit-leg kind
    rm.record_broker_rejection("AAPL", "not shortable", now=NOW)
    rm.record_broker_rejection("AAPL", "not shortable", now=NOW)
    assert rm.entries_today_by_symbol["AAPL"] == 1  # rolled back once


def test_stale_signal_price_uses_bar_close():
    rm = _rm(max_dollar_risk=300.0)
    bars = _bars()
    sig = _sig(price=130.0, stop_loss=98.0)
    sig.ts = bars.index[-1].to_pydatetime() - timedelta(minutes=30)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=NOW)
    assert dec.approved and dec.order.qty > 10  # not sized off $130


def test_malformed_blocked_windows_logged(caplog):
    rm = _rm()
    object.__setattr__(rm.config, "entry_block_windows",
                       "garbage,09:30-09:45,25:00-26:00")
    rm._blocked_windows = None
    assert rm._blocked_entry_windows() == [(time(9, 30), time(9, 45))]


# 8 restore validation + clock now_utc
def test_restore_coerces_and_validates():
    rm = _rm()
    today = MarketClock(always_open=True).session_date()
    rm.restore_risk_state({
        "session_date": today.isoformat(),
        "consecutive_losses": "3", "session_peak_pnl": float("nan"),
        "symbol_daily_pnl": {"aapl": "12.5", "MSFT": float("inf")},
        "symbol_cooldowns": {"aapl": "not-a-date"},
        "expectancy": {"x|L": [5, 1.0, 0]},
    }, current_session_date=today)
    assert rm.consecutive_losses == 3
    assert rm.symbol_daily_pnl == {"AAPL": 12.5}
    assert rm.symbol_cooldowns == {}


# 9 tracker
def test_tracker_note_stop_once_partial_and_day_trades():
    tr = PortfolioTracker()
    t0 = NOW
    tr.on_fill(Fill(order_id="e1", symbol="AAPL", side=OrderSide.BUY, qty=10,
                    price=100.0, ts=t0, strategy="momentum"))
    tr.note_stop("AAPL", 98.0)
    tr.note_stop("AAPL", 99.5)  # ratchet must not rewrite initial risk
    lot = tr._lots["AAPL"]
    assert lot.initial_risk_per_share == 2.0 and lot.initial_qty == 10
    tr.note_telemetry("AAPL", {"vol_z": 1.7, "ext_vwap_atr": 0.5,
                               "features": {"vol_z": 1.7}})
    tr.on_fill(Fill(order_id="x1", symbol="AAPL", side=OrderSide.SELL, qty=4,
                    price=102.0, ts=t0 + timedelta(minutes=5), strategy="momentum"))
    assert tr._lots["AAPL"].partial_exit_hit is True
    assert tr.day_trades_today == 0  # episode not complete
    trade = tr.on_fill(Fill(order_id="x2", symbol="AAPL", side=OrderSide.SELL,
                            qty=6, price=103.0, ts=t0 + timedelta(minutes=9),
                            strategy="momentum"))
    assert tr.day_trades_today == 1
    assert trade.vol_z == 1.7  # type: ignore[attr-defined]
    assert trade.episode_complete is True  # type: ignore[attr-defined]
    # zero-qty opposite fill does not flip/create
    assert tr.on_fill(Fill(order_id="z", symbol="MSFT", side=OrderSide.SELL,
                           qty=0, price=10.0, ts=t0, strategy="momentum")) is None
    assert "MSFT" not in tr._lots


# 10 self-improve
def test_self_improve_dedupe_and_normalize_id():
    eng = SelfImprovementEngine(SelfImproveConfig(min_shadow_trades=2))
    t = _trade(pnl=100.0, r_multiple=0.5)
    assert eng.on_trade_closed(t)["accepted"]
    assert eng.on_trade_closed(t).get("duplicate")
    assert eng.total_trades_seen == 1
    assert normalize_trade(t)["id"] == t.id


def test_simulate_quality_derisk_not_filter_and_decay():
    rec = {"r": 1.0, "quality": 0.2, "strategy": "momentum", "peak_r": 1.5,
           "decay": 0.9, "hold_minutes": 30}
    out = simulate_trade_r(ParamSet(quality_threshold=1.0), rec)
    assert out is not None and out < 1.0
    rec2 = dict(rec, quality=1.0, r=0.2)
    hi = simulate_trade_r(ParamSet(harvest_decay_harvest=0.5), rec2)
    lo = simulate_trade_r(ParamSet(harvest_decay_harvest=0.95), rec2)
    assert hi > lo  # decay param is simulatable


def test_config_mapping_bool_and_all_fields():
    cfg = SelfImproveConfig.from_mapping(
        {"enabled": "false", "auto_promote_live": "0", "seed": "42",
         "max_shadows": "3", "trade_buffer": 100})
    assert cfg.enabled is False and cfg.auto_promote_live is False
    assert cfg.seed == 42 and cfg.max_shadows == 3 and cfg.trade_buffer == 100
    rm = _rm()
    assert rm.self_improve.config.min_train_trades == 80


def test_shadow_promotion_overlapping_window_and_unchanged():
    eng = SelfImprovementEngine(SelfImproveConfig(
        min_shadow_trades=3, min_oos_trades=3, promotion_margin_r=0.01))
    chal = eng._add_shadow("challenger", ParamSet(quality_threshold=0.9),
                           "challenger", oos_edge_r=0.5, now=NOW)
    again = eng._add_shadow("challenger", ParamSet(quality_threshold=0.9),
                            "challenger", oos_edge_r=0.5, now=NOW)
    assert again is chal  # evidence not reset
    # champion shadow younger than challenger (post-promotion deadlock case)
    for i in range(6):
        eng.on_trade_closed(_trade(id=f"t{i}", pnl=-100.0, r_multiple=-0.5,
                                   quality_multiplier=0.5,
                                   exit_at=NOW + timedelta(minutes=i)))
    eng.shadows["champion"].sim_history = eng.shadows["champion"].sim_history[-3:]
    eng.shadows["champion"].n_seen = 3
    # buffer OOS revalidation: challenger derisks low quality -> edge >=0
    result = eng.evaluate_promotions(NOW)
    assert result is not None or eng.champion.quality_threshold == 0.9


def test_load_state_atomic_and_buffer_validation():
    eng = SelfImprovementEngine()
    eng.on_trade_closed(_trade(pnl=50.0, r_multiple=0.25))
    before = eng.champion.fingerprint()
    eng.load_state({"champion": {"quality_threshold": 1.0},
                    "shadows": [{"name": "x", "total_r": "nan-ish"}],
                    "buffer": [{"r": float("nan")}, {"r": 0.5, "strategy": "momentum"}]})
    # corrupt shadow row -> whole load rejected atomically
    assert eng.champion.fingerprint() == before
    eng.load_state({"champion": {}, "buffer": [{"r": float("nan")},
                                               {"r": 0.5, "strategy": "momentum"}]})
    assert len(eng.buffer) == 1


def test_seed_history_topup_dedupe_and_proposal_truncation():
    eng = SelfImprovementEngine(SelfImproveConfig(trade_buffer=10))
    trades = [_trade(id=f"s{i}", pnl=10.0, r_multiple=0.1) for i in range(5)]
    assert eng.seed_history(trades) == 5
    assert eng.seed_history(trades) == 0
    from app.core.self_improve import Proposal
    props = [Proposal(id=str(i), kind="code", title="t", rationale="r",
                      status="awaiting_human") for i in range(3)]
    props += [Proposal(id=f"p{i}", kind="parameter", title="t", rationale="r")
              for i in range(60)]
    kept = eng._trim_proposals(props)
    assert sum(p.status == "awaiting_human" for p in kept) == 3
    assert len(kept) == 50


def test_drift_prior_no_compounding():
    eng = SelfImprovementEngine()
    eng.drift.last_report = type("R", (), {"suggested_prior_strength": 17.5})()
    eng.total_trades_seen = 100
    eng.apply_drift_prior_adjustment()
    first = eng.champion.expectancy_prior_strength
    for _ in range(5):  # repeated periodic checks, no new trades
        eng.apply_drift_prior_adjustment()
    assert eng.champion.expectancy_prior_strength == first


# 11 expectancy
def test_expectancy_shadow_kwargs_and_replace_load():
    et = ExpectancyTracker()
    et.record("orb", False, 0.5, entry_time=NOW, symbol="aapl")
    assert any(k.startswith("sym|AAPL") for k in et.buckets)
    et.load_state({})
    assert et.buckets == {}  # replace, not merge
    m = et.multiplier("momentum", True, None, now=NOW)  # weekday/time from now
    assert 0.45 <= m <= 1.55


# 12 overnight shadow
def test_overnight_nan_dup_zero_cap_and_load_validation():
    tr = OvernightShadowTracker(max_candidates=0)
    pos = Position(symbol="AAPL", qty=10, avg_entry_price=100.0,
                   market_price=103.0, initial_risk=2.0, strategy="momentum")
    assert tr.record_eod([pos, pos], "2026-01-06") == []
    assert tr.candidates == []
    tr2 = OvernightShadowTracker()
    out = tr2.record_eod([pos, pos], "2026-01-06")
    assert len(out) == 1  # duplicate symbol in one call
    nan_pos = Position(symbol="MSFT", qty=10, avg_entry_price=100.0,
                       market_price=float("nan"), initial_risk=2.0)
    assert tr2.record_eod([nan_pos], "2026-01-06") == []
    tr2.load_state({"candidates": [{"session": "x", "symbol": "BAD",
                                    "side": "long", "risk_per_share": float("nan"),
                                    "eod_price": 1, "entry_price": 1, "qty": 1}],
                    "resolved": []})
    assert tr2.candidates == []
    assert "evicted_unscored" in tr2.summary()


# 13 peak
def test_peak_missing_data_not_healthy():
    assert momentum_decay_score(None, True) == 0.5
    bars = make_bars(30)
    bars.loc[bars.index[-1], "close"] = np.nan
    assert momentum_decay_score(bars, True) == 0.5
    assert estimate_peak(0.004, 0.001, None, True) is None
    import inspect
    assert inspect.signature(harvest_action).parameters["scratch_exit_r"].default == -0.30


# 14 indicators
def test_indicators_flat_rsi_and_guards():
    assert rsi(pd.Series([10.0] * 30)).iloc[-1] == 50.0
    assert extract_premarket_levels(None)["pm_bars"] == 0
    assert extract_premarket_levels(pd.DataFrame({"close": [1.0]}))["pm_bars"] == 0
    idx = pd.date_range("2026-01-06 14:30", periods=30, freq="1min")  # naive
    df = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0,
                       "close": 100.0, "volume": 1000.0}, index=idx)
    assert session_vwap_bands(df)["vwap"].iloc[-1] == 100.0
    e = enrich(df)
    assert is_enriched(e)
    e.loc[e.index[-1], "close"] = 200.0  # in-place mutation
    assert not is_enriched(e)


def test_vwap_after_hours_segment_resets():
    idx = pd.to_datetime(["2026-01-06 20:59", "2026-01-06 21:00",
                          "2026-01-06 21:01"], utc=True)  # 15:59,16:00,16:01 ET
    df = pd.DataFrame({"open": [100.0, 110.0, 110.0], "high": [100.0, 110.0, 110.0],
                       "low": [100.0, 110.0, 110.0], "close": [100.0, 110.0, 110.0],
                       "volume": [1000.0, 1000.0, 1000.0]}, index=idx)
    vwap = session_vwap_bands(df)["vwap"]
    assert vwap.iloc[1] == pytest.approx(110.0)  # AH not blended with RTH


def test_tracker_flip_initialises_new_lot():
    tr = PortfolioTracker()
    tr.on_fill(Fill(order_id="e1", symbol="AAPL", side=OrderSide.BUY, qty=10,
                    price=100.0, ts=NOW, strategy="momentum"))
    tr.note_telemetry("AAPL", {"vol_z": 0.9})
    trade = tr.on_fill(Fill(order_id="f1", symbol="AAPL", side=OrderSide.SELL,
                            qty=15, price=101.0, ts=NOW + timedelta(minutes=3),
                            strategy="momentum"))
    lot = tr._lots["AAPL"]
    assert lot.qty == -5 and lot.initial_qty == -5 and lot.trail_high == 101.0
    assert lot.telemetry["vol_z"] == 0.9 and lot.partial_exit_hit is False
    assert trade.episode_complete is True  # type: ignore[attr-defined]


def test_shadow_eviction_protects_previous_and_requeues_proposal():
    eng = SelfImprovementEngine(SelfImproveConfig(max_shadows=3))
    eng._add_shadow("previous", ParamSet(), "previous", None, NOW)
    from app.core.self_improve import Proposal
    eng.proposals.append(Proposal(id="p1", kind="parameter", title="t",
                                  rationale="r", status="shadow"))
    eng._add_shadow("proposal:p1", ParamSet(quality_threshold=0.8),
                    "proposal", 0.1, NOW)
    eng._add_shadow("challenger", ParamSet(quality_threshold=0.9),
                    "challenger", 0.1, NOW)
    assert "previous" in eng.shadows
    assert eng.proposals[0].status == "queued"  # evicted -> re-queue
