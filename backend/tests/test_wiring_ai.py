"""Wiring-audit regression tests for backend/app/ai (fix pass).

Pins: MLRetrainer public API + telemetry defaults + meta rollback,
derisk_floor normalisation, disabled-council deterministic decisions,
circuit-breaker cooldowns/concurrency/cancellation, LLM exit/harvest
deterministic caps, unknown-telemetry handling, both-class ML gates,
atomic persistence + feature contract, regime policy copies, insights
severity/recent/model-status, and session-truncated label exclusion.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from app.ai.features import FEATURE_COLUMNS, build_training_set
from app.ai.gemini_agent import (
    DERISK_FLOOR,
    GeminiAgentCouncil,
    GeminiDecision,
    derisk_floor,
)
from app.ai.insights import InsightEngine
from app.ai.model import SignalModel
from app.ai.regime import DynamicMarketRegimeEngine
from app.ai.retrain import (
    MODEL_TRAIN_LOCK,
    MLRetrainer,
    evaluate_probabilities,
    telemetry_dataset,
)
from app.core.domain import Position, Signal, SignalAction
from tests.conftest import make_bars


def _df(close=101.5, vwap=100.5, vol_z=2.1, rsi=62.0, ema9=101.2, ema20=100.8, atr=1.0):
    now = datetime(2026, 9, 29, 10, 0, tzinfo=UTC)
    idx = [now + timedelta(minutes=i) for i in range(30)]
    return pd.DataFrame({
        "open": [100.0] * 30, "high": [102.0] * 30, "low": [99.5] * 30,
        "close": [close] * 30, "volume": [50000.0] * 30, "vwap": [vwap] * 30,
        "atr14": [atr] * 30, "vol_z": [vol_z] * 30, "rsi14": [rsi] * 30,
        "ema9": [ema9] * 30, "ema20": [ema20] * 30,
    }, index=idx)


def _sig(**kw):
    base = dict(symbol="AMD", action=SignalAction.ENTER_LONG, confidence=0.80,
                strategy="momentum", reason="Cross", price=101.5, stop_loss=100.0)
    base.update(kw)
    return Signal(**base)


def _mock_gemini(text: str):
    resp = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=resp)
    return mock_post


# ---------------------------------------------------------------- derisk_floor

@pytest.mark.parametrize("verdict,mult,exp_verdict,exp_mult", [
    ("DERISK", float("nan"), "DERISK", DERISK_FLOOR),      # NaN was 1.0
    ("DERISK", float("inf"), "DERISK", DERISK_FLOOR),
    ("DERISK", 0.0, "DERISK", DERISK_FLOOR),
    ("DERISK", 2.0, "DERISK", 1.0),
    ("APPROVED", 0.1, "DERISK", DERISK_FLOOR),             # tiny approval
    ("APPROVED", 0.4, "DERISK", 0.4),
    ("APPROVED", float("nan"), "DERISK", DERISK_FLOOR),
    ("APPROVED", 2.0, "APPROVED", 1.0),
    ("REJECTED", 1.0, "DERISK", DERISK_FLOOR),
    ("WHATEVER", 1.0, "DERISK", DERISK_FLOOR),
])
def test_derisk_floor_normalises_all_verdicts(verdict, mult, exp_verdict, exp_mult):
    dec = derisk_floor(GeminiDecision(verdict, float("nan"), "CRITICAL", "r", mult))
    assert dec.verdict == exp_verdict
    assert dec.recommended_size_multiplier == pytest.approx(exp_mult)
    assert math.isfinite(dec.confidence) and dec.trap_risk == "HIGH"


def test_derisk_floor_mechanical_stays_rejected_zero():
    dec = derisk_floor(GeminiDecision(
        "REJECTED", 0.0, "HIGH", "no history", 0.9,
        key_observation="mechanical_invalid: no history"))
    assert dec.verdict == "REJECTED" and dec.recommended_size_multiplier == 0.0


# ---------------------------------------------------------------- disabled council

@pytest.mark.asyncio
async def test_disabled_council_uses_deterministic_not_rubber_stamp():
    council = GeminiAgentCouncil(api_key="", enabled=False)
    weak = _df(close=99.0, vwap=100.5, vol_z=-0.4, rsi=38.0, ema9=99.2, ema20=100.0)
    sig = _sig(strategy="trend_pullback", confidence=0.55, price=99.0, stop_loss=None)
    dec = await council.evaluate_entry(sig, "AMD", weak)
    assert not (dec.verdict == "APPROVED" and dec.recommended_size_multiplier == 1.0)
    # Mechanical invalid still rejects when disabled.
    dec2 = await council.evaluate_entry(_sig(stop_loss=103.0), "AMD", _df())
    assert dec2.verdict == "REJECTED"


# ---------------------------------------------------------------- circuit breaker

@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 404, 500, 502])
async def test_circuit_breaker_cools_down_bad_statuses(status):
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    council._fallback_models = []
    mock_post = AsyncMock()
    mock_post.return_value.status_code = status
    mock_post.return_value.text = "err"
    with patch("httpx.AsyncClient.post", mock_post):
        await council._call_gemini({}, label="entry")
        assert council._model_cooldown[council.model] > 0
        # Second call: circuit open, no network retry.
        assert await council._call_gemini({}, label="entry") is None
    assert mock_post.call_count == 1
    await council.close()


@pytest.mark.asyncio
async def test_circuit_breaker_cancellation_sets_cooldown():
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    council._fallback_models = []

    async def hang(*a, **k):
        await asyncio.sleep(30)

    with patch("httpx.AsyncClient.post", side_effect=hang):
        task = asyncio.create_task(council._call_gemini({}, label="entry"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert council._model_cooldown.get(council.model, 0) > 0
    await council.close()


@pytest.mark.asyncio
async def test_circuit_breaker_concurrency_guard():
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    council._max_concurrent_calls = 1
    council.timeout_sec = 0.2
    # Build the client before the short semaphore test deadline starts.
    await council._get_client()
    started = asyncio.Event()

    async def slow(*a, **k):
        started.set()
        await asyncio.sleep(0.6)
        resp = MagicMock()
        resp.status_code = 200
        return resp

    with patch("httpx.AsyncClient.post", side_effect=slow):
        first = asyncio.create_task(council._call_gemini({}, label="a"))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = await council._call_gemini({}, label="b")
        assert second is None  # saturated -> deterministic fallback
        assert (await first).status_code == 200
    await council.close()


# ---------------------------------------------------------------- LLM exit/harvest caps

@pytest.mark.asyncio
async def test_llm_exit_cannot_hold_through_broken_stop():
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0,
                   market_price=97.0, stop_loss=98.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
            '{"should_exit": false, "urgency": "HOLD", "confidence": 0.95,'
            ' "target_r": 5.0, "reason": "hold"}')):
        dec = await council.evaluate_exit(pos, _df(close=97.0, vwap=100.5),
                                          10.0, -1.2, 0.1, strategy_reason="fade")
    assert dec.should_exit is True and "deterministic cap" in dec.reason
    await council.close()


@pytest.mark.asyncio
async def test_llm_exit_target_r_parsed_and_low_confidence_defers():
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0,
                   market_price=101.5, stop_loss=98.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
            '{"should_exit": false, "urgency": "EXTEND_RUNNER",'
            ' "confidence": 0.9, "target_r": 5.0, "reason": "run"}')):
        dec = await council.evaluate_exit(pos, _df(), 10.0, 0.5, 0.6)
    assert dec.should_exit is False and dec.target_r == 5.0
    # Low-confidence HOLD on a broken position defers to deterministic.
    broken = Position(symbol="XYZ", qty=100, avg_entry_price=100.0,
                      market_price=99.0, stop_loss=98.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
            '{"should_exit": false, "urgency": "HOLD", "confidence": 0.1,'
            ' "reason": "maybe"}')):
        dec2 = await council.evaluate_exit(
            broken, _df(close=99.0, vwap=100.5), 10.0, -0.4, 0.1,
            strategy_reason="fade")
    assert dec2.should_exit is True
    await council.close()


@pytest.mark.asyncio
async def test_llm_harvest_nan_peak_cannot_harvest_all():
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0,
                   market_price=101.5, stop_loss=98.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
            '{"action": "HARVEST_ALL", "target_r": 3.0,'
            ' "confidence": 0.9, "reason": "climax"}')):
        dec = await council.evaluate_profit_harvest(
            pos, _df(), cur_r=1.0, peak_r=float("nan"), current_target_r=1.0)
    assert dec.action == "BANK_50"
    await council.close()


@pytest.mark.asyncio
async def test_llm_harvest_cannot_extend_through_broken_structure():
    council = GeminiAgentCouncil(api_key="k", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0,
                   market_price=97.0, stop_loss=98.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
            '{"action": "EXTEND_RUNNER", "target_r": 5.0,'
            ' "confidence": 0.9, "reason": "run"}')):
        dec = await council.evaluate_profit_harvest(
            pos, _df(close=97.0, vwap=100.5), cur_r=2.0, peak_r=3.5,
            current_target_r=3.0)
    assert dec.action != "EXTEND_RUNNER"
    await council.close()


# ---------------------------------------------------------------- deterministic council unknowns

def test_unknown_indicators_are_not_bearish_cross_or_neutral():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    df = _df().drop(columns=["vol_z", "rsi14", "ema9", "ema20"])
    t = council._extract_entry_telemetry(_sig(), "AMD", df, 100_000.0, None, None, 0.0)
    assert t["ema9_vs_ema20"] == "UNKNOWN"
    assert t["volume_z_score"] is None and t["rsi14"] is None
    assert set(t["unknown_fields"]) >= {"vol_z", "rsi14", "ema9", "ema20"}
    # Short into unknown EMA must not read as bearish/bullish trap;
    # breakout with unknown volume derisks instead of fakeout-rejecting.
    dec = council._deterministic_evaluate_entry(
        _sig(strategy="orb"), "AMD", df, 100_000.0, None, None, 0.0)
    assert dec.verdict == "DERISK" and dec.recommended_size_multiplier <= 0.5
    assert "unknown" in dec.reason.lower()


def test_named_approval_respects_quality_gate_and_strategy():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    # Prime-momentum named approval must still pass the quality gate:
    # force a weak quality score and assert it derisks (named approvals
    # used to bypass the gate entirely).
    sig = _sig(confidence=0.40, stop_loss=None)
    with patch.object(council, "_entry_quality_score", return_value=3.0):
        dec = council._deterministic_evaluate_entry(
            sig, "AMD", _df(), 100_000.0, None, None, 0.0)
    assert dec.verdict == "DERISK"
    assert dec.recommended_size_multiplier == DERISK_FLOOR
    # Reversion long in prime-momentum shape is not a momentum approval.
    sig2 = _sig(strategy="vwap_reversion", confidence=0.40, stop_loss=None)
    dec2 = council._deterministic_evaluate_entry(sig2, "AMD", _df(), 100_000.0, None, None, 0.0)
    assert dec2.key_observation != "Prime momentum continuation"


def test_reversion_long_prior_loss_reclaim_and_macro_exemption():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    # vwap_reversion long dipping below VWAP after a prior loss: the dip
    # is the setup, not a failed reclaim.
    df = _df(close=99.8, vwap=100.5, vol_z=1.0, rsi=35.0, ema9=99.5, ema20=100.0)
    sig = _sig(strategy="vwap_reversion", price=99.8, stop_loss=98.5)
    dec = council._deterministic_evaluate_entry(
        sig, "AMD", df, 100_000.0, None, None, 10.0)
    assert "Repeat ticker loss" not in dec.reason


def test_sec_hazard_trap_risk_enum_and_shield_failure_logged():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    with patch("app.data.sec_edgar.SecEdgarShield.check_dilution_sync",
               return_value=(True, "dilution")):
        dec = council._deterministic_entry_rules(
            _sig(), "AMD", _df(), 100_000.0, None, None, 0.0)
    assert dec.trap_risk in ("LOW", "MEDIUM", "HIGH")
    with patch("app.data.sec_edgar.SecEdgarShield.check_dilution_sync",
               side_effect=RuntimeError("boom")), \
            patch("app.ai.gemini_agent.applog") as log:
        council._deterministic_entry_rules(_sig(), "AMD", _df(), 100_000.0, None, None, 0.0)
    assert any("SEC dilution shield" in str(c) for c in log.warning.call_args_list)


# ---------------------------------------------------------------- ML gates / persistence

def test_evaluate_probabilities_nan_is_neutral_not_perfect():
    m = evaluate_probabilities([1, 1, 0, 0], [float("nan")] * 4)
    assert m.auc == 0.5 and m.brier == pytest.approx(0.25)


def _separable3(n=900, seed=0):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, 4))
    score = X[:, 0] + X[:, 1]
    y = np.where(score > 0.7, 1, np.where(score < -0.7, -1, 0))
    return X, y


def test_retrainer_both_class_gates_and_public_api(tmp_path):
    X, y = _separable3()
    retrainer = MLRetrainer(min_samples=200, min_oos_samples=50,
                            feature_names=["a", "b", "c", "d"])
    result = retrainer.retrain_if_due(
        X=X, y=y, timestamps=list(range(len(y))), drift_requested=True,
        models_dir=tmp_path)
    assert result.status == "promoted"
    assert result.challenger_metrics.auc > 0.8
    assert result.challenger_metrics_negative.auc > 0.8
    assert retrainer.incumbent is not None and retrainer.challenger is retrainer.incumbent
    meta = json.loads((tmp_path / "signal_model.meta.json").read_text())
    assert meta["features"] == ["a", "b", "c", "d"]
    assert meta["validation_auc"] is not None
    assert meta["validation_auc_negative"] is not None
    # Not due again immediately.
    assert retrainer.retrain_if_due(X=X, y=y).status == "not_due"
    assert retrainer.train_lock is MODEL_TRAIN_LOCK


def test_retrainer_rollback_restores_meta(tmp_path):
    X, y = _separable3()
    retrainer = MLRetrainer(min_samples=200, min_oos_samples=50)
    assert retrainer.retrain(X, y, timestamps=list(range(len(y)))).status == "promoted"
    first, first_meta = retrainer.incumbent, dict(retrainer.incumbent_meta)
    X2, y2 = _separable3(seed=7)
    result2 = retrainer.retrain(
        X2, y2, timestamps=list(range(len(y2))),
        incumbent_predict=lambda X_oos: np.full(len(X_oos), 0.5),
        incumbent_predict_negative=lambda X_oos: np.full(len(X_oos), 0.5))
    assert result2.status == "promoted"
    assert retrainer.rollback() is True
    assert retrainer.incumbent is first
    assert retrainer.incumbent_meta == first_meta


def test_retrainer_save_without_incumbent_refuses(tmp_path):
    with pytest.raises(ValueError):
        MLRetrainer().save(tmp_path)
    assert not list(tmp_path.iterdir())


def test_telemetry_dataset_persisted_fields_and_objects():
    records = [
        {"r_multiple": 1.0, "quality_multiplier": 1.2, "ml_probability": 0.7,
         "ai_confidence": 0.8, "exit_at": "2026-01-01T00:00:00+00:00"},
        {"r": -1.0, "quality": 0.5, "ml_probability": 0.3, "confidence": 0.6,
         "ts": "2026-01-02T00:00:00+00:00"},
        {"quality_multiplier": 1.0, "ml_probability": 0.9, "ai_confidence": 0.9},  # no R
        {"r_multiple": 2.0, "ml_probability": 0.9},  # missing features
    ]
    X, y, ts = telemetry_dataset(records)  # defaults = persisted fields
    assert X.shape == (2, 3) and y.tolist() == [1, 0] and len(ts) == 2


def test_signal_model_load_enforces_feature_contract(tmp_path):
    import joblib
    from sklearn.ensemble import HistGradientBoostingClassifier

    rng = np.random.default_rng(0)
    X = rng.normal(size=(300, len(FEATURE_COLUMNS)))
    y = np.where(X[:, 0] > 0.5, 1, np.where(X[:, 0] < -0.5, -1, 0))
    model = HistGradientBoostingClassifier(max_iter=20, early_stopping=False)
    model.fit(X, y)
    joblib.dump(model, tmp_path / "signal_model.joblib")
    # Meta without features: contract cannot be proven -> ignored.
    (tmp_path / "signal_model.meta.json").write_text(json.dumps({"samples": 300}))
    assert SignalModel(tmp_path).is_trained is False
    (tmp_path / "signal_model.meta.json").write_text(
        json.dumps({"samples": 300, "features": FEATURE_COLUMNS}))
    assert SignalModel(tmp_path).is_trained is True


def test_signal_model_proba_failure_consistent(tmp_path):
    model = SignalModel(tmp_path)
    row = pd.Series({c: 0.1 for c in FEATURE_COLUMNS})
    row["rsi14"] = 55.0
    broken = MagicMock()
    broken.classes_ = np.array([-1, 0, 1])
    broken.predict_proba.side_effect = RuntimeError("corrupt")
    model._model = broken
    assert model.p_up(row) == 0.0  # not heuristic rescue
    model._model = broken
    assert model.score_action(row, SignalAction.ENTER_LONG) == 0.0
    assert model.train_lock is MODEL_TRAIN_LOCK


def test_signal_model_train_meta_symbols_only_included(tmp_path):
    bars = make_bars(3000)
    model = SignalModel(tmp_path)
    info = model.train({"AMD": bars, "TINY": bars.iloc[:50]})
    if info.get("promoted"):
        assert info["symbols"] == ["AMD"]
        assert info["features"] == FEATURE_COLUMNS
        assert "validation_auc_negative" in info
    else:  # gate refusal is also a valid outcome; symbols not claimed
        assert info["promoted"] is False


# ---------------------------------------------------------------- regime / insights

def test_regime_policy_is_copy_and_multiplier():
    engine = DynamicMarketRegimeEngine()
    policy = engine.get_regime_strategy_policy("BEAR_TREND")
    policy["quarantined_strategies"].add("orb")
    policy["max_open_positions"] = 999
    fresh = engine.get_regime_strategy_policy("BEAR_TREND")
    assert "orb" not in fresh["quarantined_strategies"]
    assert fresh["max_open_positions"] != 999
    assert engine.strategy_multiplier("momentum", "BEAR_TREND") == 0.30
    assert engine.strategy_multiplier("bear_momentum", "BEAR_TREND") == 1.0
    assert engine.strategy_multiplier("unknown_strat", "BEAR_TREND") == 0.5
    assert engine.is_strategy_quarantined("", "BEAR_TREND") is False


def test_insights_recent_zero_and_exit_severity_and_retrain_meta():
    eng = InsightEngine()
    eng.on_risk_event("t", "d")
    assert eng.recent(0) == [] and len(eng.recent(1)) == 1
    assert eng.on_gemini_decision("A", "HOLD", "x").severity == "info"
    assert eng.on_gemini_decision("A", "EXIT_CONFIRMED", "x").severity == "warning"
    assert eng.on_gemini_decision("A", "EXTEND_RUNNER", "x").severity == "success"
    item = eng.on_model_status({"oos": {"auc": 0.61}, "oos_negative": {"auc": 0.58},
                                "samples": 500, "trained_at": "2026-01-01"})
    assert "0.610" in item.detail and "0.580" in item.detail
    assert not hasattr(eng, "llm_narrative")


# ---------------------------------------------------------------- features labels

def test_label_horizon_session_truncation_excluded():
    # Two sessions; bars near session end must not get fabricated chop
    # labels from a horizon that crosses the overnight gap.
    frames = []
    for day in (29, 30):
        idx = pd.date_range(f"2026-09-{day} 14:30", periods=120, freq="1min", tz="UTC")
        frames.append(pd.DataFrame({
            "open": 100.0, "high": 100.05, "low": 99.95, "close": 100.0,
            "volume": 10000.0,
        }, index=idx))
    df = pd.concat(frames)
    X, y = build_training_set(df, horizon_bars=15, threshold_pct=0.10)
    # No label row may start within 15 bars of a session end.
    for ts in X.index:
        minute = ts.hour * 60 + ts.minute
        session_end = 14 * 60 + 30 + 119
        assert minute + 15 <= session_end
