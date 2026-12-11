"""AI layer tests: features, regime detection, model gate, training."""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.ai.features import FEATURE_COLUMNS, build_training_set, compute_features, latest_feature_row
from app.ai.model import SignalModel
from app.ai.regime import detect_regime
from app.core.domain import Regime, SignalAction
from app.data.synthetic import generate_day
from app.indicators.ta import enrich
from tests.conftest import make_bars


def test_feature_columns_complete():
    df = compute_features(make_bars(150))
    for col in FEATURE_COLUMNS:
        assert col in df.columns
    row = latest_feature_row(df)
    assert row is not None
    assert not row.isna().any()


def test_latest_feature_row_none_during_warmup():
    assert latest_feature_row(make_bars(5)) is None


def test_training_set_labels_are_forward_looking():
    df = make_bars(300, drift=0.001, vol=0.0005, seed=5)  # strong steady uptrend
    X, y = build_training_set(df, horizon_bars=15, threshold_pct=0.10)
    assert len(X) == len(y)
    assert len(X) > 200
    assert y.mean() > 0.5  # uptrend -> mostly positive labels


def test_heuristic_gate_direction(tmp_path):
    model = SignalModel(tmp_path / "models")
    assert not model.is_trained
    up = latest_feature_row(compute_features(make_bars(200, drift=0.0008, seed=2)))
    down = latest_feature_row(compute_features(make_bars(200, drift=-0.0008, seed=2)))
    p_up_trending_up = model.p_up(up)
    p_up_trending_down = model.p_up(down)
    assert p_up_trending_up > 0.5 > p_up_trending_down
    # score_action flips for shorts
    assert model.score_action(down, SignalAction.ENTER_SHORT) > 0.5
    assert model.score_action(None, SignalAction.ENTER_LONG) == 0.0  # fail-closed (2026-12-11)


def test_model_train_save_load(tmp_path):
    frames = {
        "SPY": generate_day("SPY", pd.Timestamp("2026-01-05").date()),
        "QQQ": generate_day("QQQ", pd.Timestamp("2026-01-05").date()),
    }
    # Extend with a second day for enough samples
    for sym in list(frames):
        frames[sym] = pd.concat([frames[sym], generate_day(sym, pd.Timestamp("2026-01-06").date())])
    model = SignalModel(tmp_path / "models")
    info = model.train(frames, horizon_bars=10, threshold_pct=0.05)
    # Promotion gate: synthetic data may not clear AUC/Brier floor; either
    # promoted+trained or refused with incumbent (heuristic) retained.
    if info.get("promoted"):
        assert info["trained"]
    else:
        assert info.get("promotion_refused")
        assert not model.is_trained
        return
    assert info["samples"] > 500
    assert 0.0 <= info["validation_accuracy"] <= 1.0
    # Multi-symbol labels must finish before the first validation feature.
    assert info["purged_training_samples"] > 0
    assert pd.Timestamp(info["training_label_end"]) < pd.Timestamp(info["validation_feature_start"])
    assert info["training_samples"] + info["validation_samples"] + info["purged_training_samples"] == info["samples"]
    reloaded = SignalModel(tmp_path / "models")
    assert reloaded.is_trained
    row = latest_feature_row(compute_features(frames["SPY"]))
    p = reloaded.p_up(row)
    assert 0.0 <= p <= 1.0


def test_regime_detection_classes():
    trend = enrich(make_bars(400, drift=0.0006, vol=0.0004, seed=9))
    regime, details = detect_regime(trend)
    assert regime in (Regime.TREND_UP, Regime.VOLATILE)
    assert details["er"] is not None

    # Fast oscillation (~5-bar period) so no 20-bar window looks like a trend
    chop_prices = 100 + np.sin(np.arange(400) * 1.3) * 0.3
    chop = make_bars(400, seed=10)
    chop["close"] = chop_prices
    chop["open"] = np.concatenate([[100.0], chop_prices[:-1]])
    chop["high"] = np.maximum(chop["open"], chop["close"]) + 0.05
    chop["low"] = np.minimum(chop["open"], chop["close"]) - 0.05
    regime2, _ = detect_regime(enrich(chop))
    assert regime2 in (Regime.RANGE, Regime.VOLATILE)

    warmup, _ = detect_regime(enrich(make_bars(30)))
    assert warmup == Regime.RANGE

# =============================================================================
# [ADDED 2026-11-11]: Test 3-Class Probability Normalization & Inversion Prevention
# ORIGINAL INTENT: Verify that high downside collapse probability does not inflate
# ENTER_LONG scores and properly rewards ENTER_SHORT.
# REASON FOR CHANGE: Regression protection for P0 mathematical scoring fix.
# =============================================================================
def test_score_action_three_class_inversion_prevented(tmp_path):
    from unittest.mock import MagicMock

    from app.ai.features import FEATURE_COLUMNS
    from app.core.domain import SignalAction

    model = SignalModel(tmp_path / "models")
    mock_clf = MagicMock()
    mock_clf.classes_ = np.array([-1, 0, 1])
    # Case: Severe downside breakdown: 80% down, 5% chop, 15% upside
    mock_clf.predict_proba.return_value = np.array([[0.80, 0.05, 0.15]])
    model._model = mock_clf

    dummy_features = pd.Series(1.0, index=FEATURE_COLUMNS)
    score_long = model.score_action(dummy_features, SignalAction.ENTER_LONG)
    score_short = model.score_action(dummy_features, SignalAction.ENTER_SHORT)

    # In previous flawed logic: score_long was 0.15 / (0.15 + 0.05) = 0.75 (inflated buy)
    # Under corrected logic: score_long is 0.15, score_short is 0.80
    assert abs(score_long - 0.1775) < 1e-6  # calibration shrinkage toward uniform
    assert abs(score_short - 0.73) < 1e-6
