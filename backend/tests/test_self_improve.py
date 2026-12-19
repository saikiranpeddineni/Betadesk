"""Safe self-improvement loop tests (2026-12-11).

Synthetic data only. The loop must: stay inside bounds, rank parameters
out-of-sample, shadow before promoting, refuse live auto-promotion by
default, roll back degrading champions, and never auto-apply code-level
proposals.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.ai.retrain import (
    MLRetrainer,
    NumpyLogistic,
    auc_score,
    brier_score,
    calibration_error,
    evaluate_probabilities,
    telemetry_dataset,
)
from app.config import RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import TradeRecord
from app.core.self_improve import (
    PARAM_BOUNDS,
    DriftMonitor,
    ParamSet,
    Proposal,
    SelfImproveConfig,
    SelfImprovementEngine,
    ShadowVariant,
    deterministic_postmortem,
    normalize_trade,
    optimize,
    population_stability_index,
    score_params,
    simulate_trade_r,
    walk_forward_score,
)
from app.risk.manager import RiskManager

BASE = datetime(2026, 1, 1, tzinfo=UTC)


def quality_pattern(n: int, start: int = 0) -> list[dict]:
    """Low-quality trades lose, high-quality trades win. Clean signal."""
    rows = []
    for i in range(start, start + n):
        high = i % 2 == 0
        rows.append({
            "r": 0.8 if high else -0.8,
            "quality": 1.3 if high else 0.5,
            "strategy": "momentum",
            "side": "long",
            "symbol": "TEST",
            "peak_r": 1.0 if high else 0.1,
            "hold_minutes": 30.0,
            "capture_ratio": 0.8 if high else 0.0,
            "ts": (BASE + timedelta(hours=i)).isoformat(),
            "features": {"vol_z": 1.0 if high else -1.0},
        })
    return rows


def fast_config(**kw) -> SelfImproveConfig:
    defaults = dict(min_train_trades=60, min_oos_trades=30, min_shadow_trades=20,
                    optimizer_candidates=80, retune_every_trades=10)
    defaults.update(kw)
    return SelfImproveConfig(**defaults)


# ---------------------------------------------------------------------------
# Parameter space + simulator
# ---------------------------------------------------------------------------

def test_paramset_clamps_to_bounds_and_defaults_reproduce_live():
    p = ParamSet(quality_threshold=99, orb_min_vol_z=-5, expectancy_prior_strength=0)
    assert p.quality_threshold == PARAM_BOUNDS["quality_threshold"][1]
    assert p.orb_min_vol_z == PARAM_BOUNDS["orb_min_vol_z"][0]
    assert p.expectancy_prior_strength == 5.0
    d = ParamSet.defaults()
    # [MODIFIED 2026-12-15]: Match relaxed ORB ParamSet defaults (0.5, 4.5)
    # [PREVIOUS CODE - PRESERVED]:
    # assert (d.quality_threshold, d.orb_min_vol_z, d.orb_max_ext_vwap_atr) == (0.4, 1.0, 2.5)
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align ParamSet Defaults Assertion to Option 1 (0.0, 10.0)
    # ORIGINAL INTENT: Pinned previous relaxed ORB ParamSet defaults (0.5, 4.5).
    # REASON FOR CHANGE: Option 1 sets self_improve defaults to (0.0, 10.0) so settings sync &
    # shadow evaluations match the active ORB preset cleanly.
    # SAFE ROLLBACK: Restore `(0.4, 0.5, 4.5)` commented below.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert (d.quality_threshold, d.orb_min_vol_z, d.orb_max_ext_vwap_atr) == (0.4, 0.5, 4.5)
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    assert (d.quality_threshold, d.orb_min_vol_z, d.orb_max_ext_vwap_atr) == (0.4, 0.0, 10.0)
    # =========================================================================
    assert d.expectancy_prior_strength == 12.0
    assert ParamSet.from_dict({"quality_threshold": "junk"}).quality_threshold == 0.4
    assert ParamSet.from_dict(None).fingerprint() == d.fingerprint()
    assert ParamSet(quality_threshold=0.7).diff(d) == {"quality_threshold": (0.4, 0.7)}  # (old, new)


def test_simulator_filters_and_unknown_fields_never_filter():
    p = ParamSet(quality_threshold=0.7, orb_min_vol_z=1.5, orb_max_ext_vwap_atr=2.0)
    assert simulate_trade_r(p, {"r": -1.0, "quality": 0.5, "strategy": "momentum"}) == pytest.approx(-0.4)  # derisked, not filtered
    assert simulate_trade_r(p, {"r": 1.0, "quality": 1.0, "strategy": "orb", "vol_z": 0.5}) is None
    assert simulate_trade_r(p, {"r": 1.0, "quality": 1.0, "strategy": "orb",
                                "vol_z": 2.0, "ext_vwap_atr": 3.0}) is None
    # Missing telemetry is unknown, not bad: trade is kept.
    assert simulate_trade_r(p, {"r": 1.0, "strategy": "orb"}) == 1.0
    # Non-ORB strategies ignore ORB gates.
    assert simulate_trade_r(p, {"r": 1.0, "quality": 1.0, "strategy": "momentum",
                                "vol_z": -2.0}) is not None


def test_simulator_harvest_and_scratch_are_blended_not_perfect():
    p = ParamSet.defaults()  # giveback 50% of peak, scratch -0.3R
    # Peaked +1R, closed -0.5R: tranche banked at +0.5, runner realised.
    sim = simulate_trade_r(p, {"r": -0.5, "peak_r": 1.0, "hold_minutes": 30})
    assert sim == pytest.approx(0.5 * 0.5 + 0.5 * -0.5)
    # Aged nowhere loser: blended scratch, not a perfect -0.3 exit.
    sim = simulate_trade_r(p, {"r": -1.0, "peak_r": 0.1, "hold_minutes": 30})
    assert sim == pytest.approx(0.5 * -0.3 + 0.5 * -1.0)
    # Healthy runner untouched.
    assert simulate_trade_r(p, {"r": 2.0, "peak_r": 2.2, "hold_minutes": 60}) == 2.0


def test_simulator_prior_strength_shrinks_quality_sizing():
    rec = {"r": 1.0, "quality": 1.6, "strategy": "momentum"}
    weak_prior = simulate_trade_r(ParamSet(expectancy_prior_strength=5), rec)
    strong_prior = simulate_trade_r(ParamSet(expectancy_prior_strength=100), rec)
    assert weak_prior > 1.0 > strong_prior or weak_prior > strong_prior
    assert simulate_trade_r(ParamSet.defaults(), rec) == pytest.approx(1.6)


def test_score_is_per_candidate_and_walk_forward_is_oos():
    rows = quality_pattern(100)
    champ = score_params(ParamSet.defaults(), rows)
    selective = score_params(ParamSet(quality_threshold=0.7), rows)
    assert selective.n_taken == 100 and selective.n_candidates == 100  # derisk, never filter
    assert selective.expectancy_r > champ.expectancy_r
    wf = walk_forward_score(ParamSet(quality_threshold=0.7), rows, folds=4)
    assert wf.n_candidates == 75  # first fold is never a test fold
    assert score_params(ParamSet.defaults(), []).score == 0.0


def test_normalize_trade_from_record_dict_and_missing_r():
    trade = TradeRecord(symbol="aapl", side="long", qty=10, entry_price=100,
                        exit_price=102, entry_at=BASE, exit_at=BASE + timedelta(minutes=20),
                        pnl=20, pnl_pct=2.0, r_multiple=1.0, strategy="orb",
                        quality_multiplier=1.2, peak_r=1.4)
    rec = normalize_trade(trade)
    assert rec["r"] == 1.0 and rec["hold_minutes"] == 20 and rec["symbol"] == "AAPL"
    assert normalize_trade({"pnl": 5}) is None
    iso = normalize_trade({"r_multiple": -0.5, "entry_at": BASE.isoformat(),
                           "exit_at": (BASE + timedelta(minutes=9)).isoformat()})
    assert iso["hold_minutes"] == 9


# ---------------------------------------------------------------------------
# Optimizer
# ---------------------------------------------------------------------------

def test_optimizer_deterministic_and_finds_quality_signal():
    rows = quality_pattern(240)
    cfg = fast_config()
    first = optimize(ParamSet.defaults(), rows, cfg)
    second = optimize(ParamSet.defaults(), rows, cfg)
    assert first is not None and second is not None
    assert first.best.to_dict() == second.best.to_dict()  # deterministic seed
    assert first.oos_edge_r >= cfg.promotion_margin_r
    assert first.best.quality_threshold > 0.5  # learned to skip low quality
    assert first.n_oos >= cfg.min_oos_trades
    for name, (lo, hi, _d) in PARAM_BOUNDS.items():
        assert lo <= getattr(first.best, name) <= hi


def test_optimizer_insufficient_data_and_replay_hook():
    assert optimize(ParamSet.defaults(), quality_pattern(50), fast_config()) is None
    seen = []
    result = optimize(ParamSet.defaults(), quality_pattern(240), fast_config(),
                      replay_hook=lambda p: seen.append(p) or score_params(p, quality_pattern(10)))
    assert result is not None and seen and result.replay_score is not None

    def boom(_p):
        raise RuntimeError("replay down")

    result = optimize(ParamSet.defaults(), quality_pattern(240), fast_config(), replay_hook=boom)
    assert result is not None and result.replay_score is None  # hook failure is contained


# ---------------------------------------------------------------------------
# Shadow + promotion + rollback
# ---------------------------------------------------------------------------

def test_shadow_variant_virtual_pnl():
    shadow = ShadowVariant(name="s", params=ParamSet(quality_threshold=0.7))
    for rec in quality_pattern(10):
        shadow.observe(rec)
    assert shadow.n_seen == 10 and shadow.n_taken == 10  # low quality derisked, still taken
    assert shadow.total_r > 0 and shadow.win_rate == 0.5
    assert shadow.expectancy_last(4) == pytest.approx(shadow.total_r / 10, abs=0.3)
    restored = ShadowVariant.from_state(shadow.to_state())
    assert restored.total_r == shadow.total_r and restored.params.quality_threshold == 0.7


def test_full_loop_challenger_shadows_then_promotes_in_paper():
    engine = SelfImprovementEngine(fast_config(mode="paper"))
    engine.seed_history(quality_pattern(240))
    outcome = engine.maybe_retune(force=True)
    assert outcome["status"] == "retuned" and outcome["challenger"] is not None
    assert engine.champion == ParamSet.defaults()  # not promoted yet: shadow first
    for rec in quality_pattern(10, start=1000):
        engine.on_trade_closed({**rec, "r_multiple": rec["r"], "quality_multiplier": rec["quality"]})
    assert engine.champion == ParamSet.defaults()  # below min shadow trades
    for rec in quality_pattern(30, start=2000):
        engine.on_trade_closed({**rec, "r_multiple": rec["r"], "quality_multiplier": rec["quality"]})
    assert engine.champion.quality_threshold > 0.5  # promoted after shadow proof
    assert engine.previous_champion == ParamSet.defaults()
    assert any(e["kind"] == "promoted" for e in engine.events)


def test_live_mode_never_auto_promotes_without_opt_in():
    engine = SelfImprovementEngine(fast_config(mode="live", auto_promote_live=False))
    engine.seed_history(quality_pattern(240))
    engine.maybe_retune(force=True)
    for rec in quality_pattern(60, start=1000):
        engine.on_trade_closed({**rec, "r_multiple": rec["r"], "quality_multiplier": rec["quality"]})
    assert engine.champion == ParamSet.defaults()
    assert "challenger" in engine.shadows  # still shadow-scoring for review
    assert not engine.config.auto_promote_allowed


def test_no_signal_no_challenger_and_disabled_is_noop():
    flat = [{"r": 0.2, "quality": 1.0, "strategy": "momentum", "side": "long",
             "peak_r": 0.3, "hold_minutes": 10,
             "ts": (BASE + timedelta(hours=i)).isoformat()} for i in range(240)]
    engine = SelfImprovementEngine(fast_config())
    engine.seed_history(flat)
    outcome = engine.maybe_retune(force=True)
    assert outcome["challenger"] is None

    disabled = SelfImprovementEngine(fast_config(enabled=False))
    assert disabled.on_trade_closed({"r_multiple": 1.0})["accepted"] is False
    assert disabled.maybe_retune(force=True) is None


def test_rollback_when_promoted_champion_degrades():
    engine = SelfImprovementEngine(fast_config(rollback_min_trades=10))
    # Champion takes low-quality losers; previous champion filtered them.
    engine.previous_champion = ParamSet(quality_threshold=0.9)
    engine._promoted_at_trade_count = 0
    engine.shadows["previous"] = ShadowVariant(
        name="previous", params=engine.previous_champion, role="previous")
    for _ in range(15):
        engine.on_trade_closed({"r_multiple": -1.0, "quality_multiplier": 0.5,
                                "strategy": "momentum", "side": "long", "symbol": "X"})
    assert engine.champion.quality_threshold == 0.9  # rolled back
    assert engine.previous_champion is None
    assert any(e["kind"] == "rolled_back" for e in engine.events)
    assert engine._blacklist  # bad parameter set blacklisted


def test_retune_cadence_gates():
    engine = SelfImprovementEngine(fast_config(retune_every_trades=50, retune_every_hours=24))
    engine.seed_history(quality_pattern(240))
    assert engine.retune_due(BASE) is True  # never retuned, enough data
    engine.maybe_retune(now=BASE, force=True)
    assert engine.retune_due(BASE + timedelta(hours=1)) is False
    assert engine.retune_due(BASE + timedelta(hours=25)) is True
    assert engine.maybe_retune(now=BASE + timedelta(hours=1)) is None


def test_state_roundtrip_and_corrupt_state_ignored():
    engine = SelfImprovementEngine(fast_config())
    engine.seed_history(quality_pattern(240))
    engine.maybe_retune(force=True)
    state = json.loads(json.dumps(engine.to_state()))  # must be JSON-safe
    restored = SelfImprovementEngine(fast_config())
    restored.load_state(state)
    assert restored.champion.to_dict() == engine.champion.to_dict()
    assert set(restored.shadows) == set(engine.shadows)
    assert len(restored.buffer) == len(engine.buffer)
    restored.load_state({"champion": "garbage", "shadows": [42]})  # no raise
    restored.load_state(None)


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------

def test_psi_and_drift_detection_adjusts_prior_within_bounds():
    assert population_stability_index([0.0] * 20, [0.0] * 20) == 0.0
    assert population_stability_index(list(range(100)), list(range(50, 150))) > 0.1

    good = [{"r": 0.5, "capture_ratio": 0.8, "features": {"vol_z": 1.0},
             "ts": (BASE + timedelta(hours=i)).isoformat()} for i in range(40)]
    bad = [{"r": -0.6, "capture_ratio": 0.2, "features": {"vol_z": -2.0},
            "ts": (BASE + timedelta(hours=40 + i)).isoformat()} for i in range(40)]
    monitor = DriftMonitor(window=40)
    report = monitor.evaluate(good + bad, current_prior=25.0)
    assert report.drifted and report.reasons
    assert monitor.retune_requested and monitor.retrain_requested
    assert 5.0 <= report.suggested_prior_strength < 25.0  # learn faster, bounded

    stable = DriftMonitor(window=40).evaluate(good + good, current_prior=10.0)
    assert not stable.drifted
    assert 10.0 < stable.suggested_prior_strength <= 25.0  # relax toward default


# ---------------------------------------------------------------------------
# Postmortem proposals
# ---------------------------------------------------------------------------

def test_postmortem_parameter_and_code_proposals():
    rows = quality_pattern(200)
    proposals = deterministic_postmortem(rows, ParamSet.defaults())
    titles = {p.title for p in proposals}
    assert "Raise quality threshold" in titles
    for p in proposals:
        if p.kind == "parameter":
            assert not p.requires_human_approval and p.params
            ParamSet.from_dict(p.params)  # bounded by construction
        else:
            assert p.requires_human_approval and p.params is None

    bleed = [{"r": -0.6, "strategy": "orb", "side": "long", "quality": 1.0,
              "ts": (BASE + timedelta(hours=i)).isoformat()} for i in range(60)]
    code = [p for p in deterministic_postmortem(bleed, ParamSet.defaults()) if p.kind == "code"]
    assert code and code[0].requires_human_approval and code[0].status == "awaiting_human"
    assert deterministic_postmortem(rows[:10], ParamSet.defaults()) == []


def test_llm_hook_code_proposals_forced_to_human_approval():
    def evil_hook(_rows, _champion):
        return [Proposal(id="x", kind="code", title="Rewrite risk manager",
                         rationale="trust me", params=ParamSet.defaults().to_dict(),
                         requires_human_approval=False, status="queued")]

    engine = SelfImprovementEngine(fast_config(), llm_hook=evil_hook)
    engine.seed_history(quality_pattern(240))
    engine.maybe_retune(force=True)
    proposal = engine.proposals[-1]
    assert proposal.requires_human_approval and proposal.status == "awaiting_human"
    assert proposal.params is None  # never auto-applied


# ---------------------------------------------------------------------------
# Config / risk-manager / engine wiring
# ---------------------------------------------------------------------------

def test_config_flags_defaults_and_preset():
    risk = RiskConfig()
    assert risk.self_improve_enabled is True
    assert risk.self_improve_auto_promote_paper is True
    assert risk.self_improve_auto_promote_live is False
    assert risk.self_improve_promotion_margin_r == 0.05
    settings = Settings(_env_file=None)
    forwarded = settings.risk_config()
    assert forwarded.self_improve_enabled == settings.self_improve_enabled
    assert forwarded.self_improve_min_shadow_trades == 30
    preset = json.loads(
        (Path(__file__).parents[1] / "app" / "presets" / "active_settings.json").read_text())
    assert preset["risk_config"]["self_improve_enabled"] is True
    assert preset["risk_config"]["self_improve_auto_promote_live"] is False
    # Preset risk config must validate against the model (no drift).
    RiskConfig(**{**RiskConfig().model_dump(), **preset["risk_config"]})


def test_risk_manager_feeds_loop_and_persists_state():
    rm = RiskManager(RiskConfig(), MarketClock(always_open=True), mode="paper")
    trade = TradeRecord(symbol="AAPL", side="long", qty=10, entry_price=100,
                        exit_price=99, entry_at=BASE, exit_at=BASE + timedelta(minutes=30),
                        pnl=-10, pnl_pct=-1.0, r_multiple=-1.0, strategy="orb",
                        quality_multiplier=0.5, peak_r=0.1)
    rm.on_trade_closed(trade, now=BASE + timedelta(minutes=30))
    assert len(rm.self_improve.buffer) == 1
    assert rm.self_improve.shadows["champion"].n_seen == 1
    state = rm.get_risk_state()
    assert state["self_improve"]["buffer"]
    rm2 = RiskManager(RiskConfig(), MarketClock(always_open=True), mode="paper")
    rm2.restore_risk_state(state)
    assert len(rm2.self_improve.buffer) == 1
    # Periodic check is safe with insufficient data.
    assert rm.self_improve_periodic_check(force=True)["status"] == "insufficient_trades"


def test_risk_manager_quality_threshold_derisks_never_bans():
    from app.core.domain import Signal, SignalAction

    rm = RiskManager(RiskConfig(), MarketClock(always_open=True), mode="paper")
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.5,
                 strategy="orb")
    from datetime import time as dtime

    before = rm.learned_quality_multiplier(sig, None, dtime(10, 30), weekday=0, now=BASE)
    rm.self_improve.champion = ParamSet(quality_threshold=1.1)
    after = rm.learned_quality_multiplier(sig, None, dtime(10, 30), weekday=0, now=BASE)
    assert 0.30 <= after < before  # derisked to exploration floor, still tradeable


def test_engine_applies_champion_orb_params_only_after_change():
    from app.core.engine import TradingEngine

    engine = TradingEngine.__new__(TradingEngine)
    orb = SimpleNamespace(name="orb", params={"min_vol_z": 9.9, "max_ext_vwap_atr": 9.9,
                                              "max_ext_vwap_atr_long": 9.9})
    engine.strategies = [orb]
    engine.risk = SimpleNamespace(self_improve=SelfImprovementEngine(fast_config()))
    engine._apply_self_improve_params()  # defaults: manual params untouched
    assert orb.params["min_vol_z"] == 9.9
    engine.risk.self_improve.champion = ParamSet(orb_min_vol_z=1.8, orb_max_ext_vwap_atr=2.0)
    engine._apply_self_improve_params()
    assert orb.params["min_vol_z"] == 1.8 and orb.params["max_ext_vwap_atr_long"] == 2.0


def test_orb_rebuild_and_partial_champion_rollback():
    from app.core.engine import TradingEngine

    engine = TradingEngine.__new__(TradingEngine)
    loop = SelfImprovementEngine(fast_config())
    engine.risk = SimpleNamespace(self_improve=loop)
    loop.champion = ParamSet(orb_min_vol_z=1.8, orb_max_ext_vwap_atr=2.0)
    for baseline in ({"min_vol_z": 0.1}, {"min_vol_z": 0, "max_ext_vwap_atr": 10}):
        orb = SimpleNamespace(name="orb", params=baseline.copy())
        engine.strategies = [orb]
        engine._apply_self_improve_params()
        assert orb.params["min_vol_z"] == 1.8
    loop.champion = ParamSet(orb_min_vol_z=1.8)
    engine._apply_self_improve_params()
    assert orb.params == {**baseline, "min_vol_z": 1.8}
    loop.champion = ParamSet.defaults()
    engine._apply_self_improve_params()
    assert orb.params == baseline
    loop.champion = ParamSet(orb_min_vol_z=1.8)
    engine._apply_self_improve_params()
    orb.params["min_vol_z"] = 0.2
    loop.champion = ParamSet.defaults()
    engine._apply_self_improve_params()
    assert orb.params["min_vol_z"] == 0.2


# ---------------------------------------------------------------------------
# ML retraining hook
# ---------------------------------------------------------------------------

def test_ml_metrics_known_values():
    assert auc_score([0, 0, 1, 1], [0.1, 0.4, 0.6, 0.9]) == 1.0
    assert auc_score([0, 1], [0.5, 0.5]) == 0.5
    assert brier_score([1, 0], [1.0, 0.0]) == 0.0
    assert calibration_error([1, 0], [0.9, 0.1]) == pytest.approx(0.1)
    metrics = evaluate_probabilities([1, 1, 0, 0], [0.9, 0.8, 0.2, 0.1])
    assert metrics.auc == 1.0 and metrics.base_rate == 0.5


def separable(n=800, seed=0):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, 4))
    y = (X[:, 0] + X[:, 1] > 0).astype(int)
    return X, y


def test_ml_retrain_promotes_separable_and_rolls_back():
    X, y = separable()
    retrainer = MLRetrainer(min_samples=200, min_oos_samples=50)
    assert retrainer.due(total_samples=800)
    result = retrainer.retrain(X, y, timestamps=list(range(len(y))))
    assert result.status == "promoted"
    assert result.challenger_metrics.auc > 0.9
    assert result.challenger_metrics.brier < 0.2
    assert retrainer.incumbent is not None
    assert not retrainer.due(total_samples=800)  # cadence + new-sample gate

    first_model = retrainer.incumbent
    X2, y2 = separable(seed=7)
    result2 = retrainer.retrain(
        X2, y2, timestamps=list(range(len(y2))),
        incumbent_predict=lambda X_oos: np.full(len(X_oos), 0.5))  # weak incumbent
    assert result2.status == "promoted" and retrainer.previous is first_model
    assert retrainer.rollback() is True
    assert retrainer.incumbent is first_model
    assert retrainer.rollback() is False


def test_ml_retrain_rejects_worse_challenger_and_time_split():
    X, y = separable()
    retrainer = MLRetrainer(min_samples=200, min_oos_samples=50)
    # Perfect incumbent: challenger cannot beat it by the AUC margin.
    result = retrainer.retrain(
        X, y, timestamps=list(range(len(y))),
        incumbent_predict=lambda X_oos: (X_oos[:, 0] + X_oos[:, 1] > 0).astype(float))
    assert result.status == "rejected" and retrainer.incumbent is None

    # Shuffled input with timestamps must still validate (sorted by time).
    order = np.random.default_rng(3).permutation(len(y))
    result = MLRetrainer(min_samples=200, min_oos_samples=50).retrain(
        X[order], y[order], timestamps=[int(i) for i in order])
    assert result.status == "promoted" and result.n_train + result.n_oos == len(y)

    assert MLRetrainer().retrain(X[:50], y[:50]).status == "insufficient_data"


def test_ml_numpy_fallback_and_telemetry_dataset(tmp_path):
    X, y = separable(600)
    retrainer = MLRetrainer(min_samples=200, min_oos_samples=50, prefer_sklearn=False)
    result = retrainer.retrain(X, y, timestamps=list(range(len(y))))
    assert result.engine == "numpy_logistic" and result.status == "promoted"
    assert isinstance(retrainer.incumbent, NumpyLogistic)

    meta = retrainer.save(tmp_path)
    assert (tmp_path / "signal_model.joblib").exists() and meta["engine"] == "numpy_logistic"
    retrainer.save(tmp_path)  # second save creates .prev backup
    assert (tmp_path / "signal_model.joblib.prev").exists()
    assert MLRetrainer.restore_backup(tmp_path) is True

    records = quality_pattern(20)
    X_t, y_t, ts = telemetry_dataset(records, ["vol_z"])
    assert X_t.shape == (20, 1) and set(y_t.tolist()) == {0, 1} and len(ts) == 20
    X_empty, _, _ = telemetry_dataset(records, ["missing_feature"])
    assert X_empty.shape == (0, 1)
