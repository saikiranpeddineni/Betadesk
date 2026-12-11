"""Scheduled ML retraining hook with out-of-sample promotion gates.

The existing ``SignalModel.train`` overwrites the live model in place --
fine for a manual retrain, unsafe for an automatic loop. This module is
the safe path:

* Train a *challenger* on accumulated telemetry/features with a strict
  time-based split (never shuffled: future bars must not leak into train).
* Score challenger and incumbent on the same held-out slice: AUC, Brier
  score and calibration error (ECE).
* Promote only if OOS AUC improves by a margin AND Brier does not worsen
  beyond tolerance. The previous model is retained for one-step rollback.
* Scheduling is a pure ``due()`` check (cadence + new-sample count + drift
  flag from the self-improvement loop); the caller decides when to run it
  (e.g. after the close), so retraining never blocks the trading tick.

Trainer: scikit-learn HistGradientBoosting when available (same family as
``SignalModel``), otherwise a numpy logistic regression fallback. Labels
may be binary (0/1) or the model's 3-class scheme (-1/0/1); for 3-class,
metrics are computed one-vs-rest for the favourable class of interest
(default +1) and probabilities come from ``predict_proba``.
"""

from __future__ import annotations

import json
import math
import pickle
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from app.core.logging import applog

# ---------------------------------------------------------------------------
# Metrics (no sklearn dependency, so they are unit-testable anywhere)
# ---------------------------------------------------------------------------


def auc_score(y_true: Sequence[int], p: Sequence[float]) -> float:
    """Rank AUC with tie handling. 0.5 when only one class is present."""
    pairs = sorted(zip(p, y_true, strict=True))
    n_pos = sum(1 for y in y_true if y == 1)
    n_neg = len(y_true) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j + 1 < len(pairs) and pairs[j + 1][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0  # 1-based
        rank_sum += avg_rank * sum(1 for k in range(i, j + 1) if pairs[k][1] == 1)
        i = j + 1
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def brier_score(y_true: Sequence[int], p: Sequence[float]) -> float:
    if not len(y_true):
        return 1.0
    return float(np.mean([(float(pi) - float(yi)) ** 2 for yi, pi in zip(y_true, p, strict=True)]))


def calibration_error(y_true: Sequence[int], p: Sequence[float], bins: int = 10) -> float:
    """Expected calibration error: |predicted - observed| per bin, weighted."""
    if not len(y_true):
        return 1.0
    total = 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        idx = [i for i, pi in enumerate(p) if lo <= pi < hi or (b == bins - 1 and pi == 1.0)]
        if not idx:
            continue
        mean_p = float(np.mean([p[i] for i in idx]))
        mean_y = float(np.mean([y_true[i] for i in idx]))
        total += len(idx) / len(y_true) * abs(mean_p - mean_y)
    return round(total, 4)


@dataclass
class ModelMetrics:
    auc: float
    brier: float
    calibration_error: float
    n: int
    base_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(self).items()}


def evaluate_probabilities(y_true: Sequence[int], p: Sequence[float]) -> ModelMetrics:
    y = [1 if int(v) == 1 else 0 for v in y_true]
    probs = [max(0.0, min(1.0, float(v))) for v in p]
    return ModelMetrics(
        auc=round(auc_score(y, probs), 4),
        brier=round(brier_score(y, probs), 4),
        calibration_error=calibration_error(y, probs),
        n=len(y),
        base_rate=round(float(np.mean(y)) if y else 0.0, 4),
    )


# ---------------------------------------------------------------------------
# Fallback trainer (numpy logistic regression)
# ---------------------------------------------------------------------------


class NumpyLogistic:
    """Standardised L2 logistic regression; predict_proba like sklearn."""

    def __init__(self, lr: float = 0.1, epochs: int = 400, l2: float = 1.0) -> None:
        self.lr, self.epochs, self.l2 = lr, epochs, l2
        self.classes_ = np.array([0, 1])
        self._w: np.ndarray | None = None
        self._b = 0.0
        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None

    def fit(self, X: np.ndarray, y: np.ndarray) -> NumpyLogistic:
        X = np.asarray(X, dtype=float)
        y = np.asarray(y, dtype=float)
        self._mean = X.mean(axis=0)
        self._std = X.std(axis=0)
        self._std[self._std == 0] = 1.0
        Z = (X - self._mean) / self._std
        w = np.zeros(Z.shape[1])
        b = 0.0
        for _ in range(self.epochs):
            z = np.clip(Z @ w + b, -30, 30)
            p = 1.0 / (1.0 + np.exp(-z))
            grad_w = Z.T @ (p - y) / len(y) + self.l2 * w / len(y)
            grad_b = float(np.mean(p - y))
            w -= self.lr * grad_w
            b -= self.lr * grad_b
        self._w, self._b = w, b
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if self._w is None:
            raise RuntimeError("NumpyLogistic is not fitted")
        Z = (np.asarray(X, dtype=float) - self._mean) / self._std
        p = 1.0 / (1.0 + np.exp(-np.clip(Z @ self._w + self._b, -30, 30)))
        return np.column_stack([1.0 - p, p])


def _make_trainer(prefer_sklearn: bool = True) -> tuple[Any, str]:
    if prefer_sklearn:
        try:
            from sklearn.ensemble import HistGradientBoostingClassifier

            return (
                HistGradientBoostingClassifier(
                    max_iter=300, learning_rate=0.06, max_depth=6,
                    l2_regularization=1.0, early_stopping=True, random_state=42,
                ),
                "hist_gradient_boosting",
            )
        except Exception:  # noqa: BLE001 - fall back, never fail the loop
            pass
    return NumpyLogistic(), "numpy_logistic"


def _positive_proba(model: Any, X: np.ndarray, positive_class: int = 1) -> np.ndarray:
    proba = np.asarray(model.predict_proba(X), dtype=float)
    classes = list(getattr(model, "classes_", [0, 1]))
    if positive_class in classes:
        return proba[:, classes.index(positive_class)]
    # Binary fallback trained on (y == positive_class): classes are [0, 1].
    if 1 in classes:
        return proba[:, classes.index(1)]
    return np.zeros(len(X))


# ---------------------------------------------------------------------------
# Retrainer with promotion gate + rollback
# ---------------------------------------------------------------------------


@dataclass
class RetrainResult:
    status: str  # promoted | rejected | insufficient_data | not_due
    reason: str = ""
    challenger_metrics: ModelMetrics | None = None
    incumbent_metrics: ModelMetrics | None = None
    n_train: int = 0
    n_oos: int = 0
    engine: str = ""
    trained_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "challenger": self.challenger_metrics.to_dict() if self.challenger_metrics else None,
            "incumbent": self.incumbent_metrics.to_dict() if self.incumbent_metrics else None,
            "n_train": self.n_train,
            "n_oos": self.n_oos,
            "engine": self.engine,
            "trained_at": self.trained_at,
        }


@dataclass
class MLRetrainer:
    """Champion/challenger for the ML model, mirroring the parameter loop."""

    min_samples: int = 400
    min_oos_samples: int = 100
    auc_margin: float = 0.01
    brier_tolerance: float = 0.01
    cadence_hours: float = 24.0 * 7
    min_new_samples: int = 200
    prefer_sklearn: bool = True
    positive_class: int = 1

    incumbent: Any = None  # fitted model with predict_proba, or None
    previous: Any = None  # retained for rollback
    incumbent_meta: dict[str, Any] = field(default_factory=dict)
    last_trained_at: datetime | None = None
    samples_at_last_train: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)

    def due(self, now: datetime | None = None, total_samples: int = 0,
            drift_requested: bool = False) -> bool:
        now = now or datetime.now(UTC)
        if total_samples < self.min_samples:
            return False
        if drift_requested and total_samples - self.samples_at_last_train >= self.min_new_samples // 2:
            return True
        if self.last_trained_at is None:
            return True
        if total_samples - self.samples_at_last_train < self.min_new_samples:
            return False
        return (now - self.last_trained_at) >= timedelta(hours=self.cadence_hours)

    def retrain(
        self,
        X: Sequence[Sequence[float]] | np.ndarray,
        y: Sequence[int],
        timestamps: Sequence[datetime | float] | None = None,
        incumbent_predict: Callable[[np.ndarray], Sequence[float]] | None = None,
        now: datetime | None = None,
    ) -> RetrainResult:
        """Train a challenger on the early slice, judge it on the late slice.

        ``incumbent_predict`` lets the caller score the live model (e.g.
        ``SignalModel``) without handing over ownership; when omitted the
        stored incumbent model is used, and with neither, the challenger
        must simply clear an absolute AUC floor (> 0.55) to be promoted.
        Promotion swaps ``self.incumbent`` and retains the old model in
        ``self.previous`` for :meth:`rollback`. The caller persists/applies
        the promoted model to the live pipeline.
        """
        now = now or datetime.now(UTC)
        X_arr = np.asarray(X, dtype=float)
        y_arr = np.asarray(y)
        if X_arr.ndim != 2 or len(X_arr) != len(y_arr):
            return RetrainResult("insufficient_data", "X/y shape mismatch")
        finite = np.isfinite(X_arr).all(axis=1)
        X_arr, y_arr = X_arr[finite], y_arr[finite]
        if timestamps is not None:
            ts = np.asarray(
                [t.timestamp() if isinstance(t, datetime) else float(t) for t in timestamps],
                dtype=float,
            )[finite]
            order = np.argsort(ts, kind="stable")  # time-based, never shuffled
            X_arr, y_arr = X_arr[order], y_arr[order]
        n = len(X_arr)
        if n < self.min_samples:
            return RetrainResult("insufficient_data", f"{n} samples < {self.min_samples}")
        split = max(int(n * 0.7), n - max(self.min_oos_samples, int(n * 0.3)))
        split = min(split, n - self.min_oos_samples)
        if split < 50:
            return RetrainResult("insufficient_data", "training slice too small")
        X_train, X_oos = X_arr[:split], X_arr[split:]
        y_train, y_oos = y_arr[:split], y_arr[split:]
        y_oos_bin = [1 if int(v) == self.positive_class else 0 for v in y_oos]
        if len(set(y_oos_bin)) < 2 or len(set(int(v) for v in y_train)) < 2:
            return RetrainResult("insufficient_data", "single-class slice; cannot validate")

        model, engine = _make_trainer(self.prefer_sklearn)
        # Numpy fallback is binary: train it on the favourable-class label.
        y_fit = y_train if engine != "numpy_logistic" else np.array(
            [1 if int(v) == self.positive_class else 0 for v in y_train]
        )
        model.fit(X_train, y_fit)
        challenger_metrics = evaluate_probabilities(
            y_oos_bin, _positive_proba(model, X_oos, self.positive_class)
        )

        incumbent_metrics: ModelMetrics | None = None
        if incumbent_predict is not None:
            incumbent_metrics = evaluate_probabilities(y_oos_bin, incumbent_predict(X_oos))
        elif self.incumbent is not None:
            incumbent_metrics = evaluate_probabilities(
                y_oos_bin, _positive_proba(self.incumbent, X_oos, self.positive_class)
            )

        if incumbent_metrics is None:
            promote = challenger_metrics.auc > 0.55
            reason = f"no incumbent; OOS AUC {challenger_metrics.auc:.3f} vs 0.55 floor"
        else:
            auc_ok = challenger_metrics.auc >= incumbent_metrics.auc + self.auc_margin
            brier_ok = challenger_metrics.brier <= incumbent_metrics.brier + self.brier_tolerance
            promote = auc_ok and brier_ok
            reason = (
                f"OOS AUC {challenger_metrics.auc:.3f} vs incumbent {incumbent_metrics.auc:.3f} "
                f"(margin {self.auc_margin}), Brier {challenger_metrics.brier:.3f} vs "
                f"{incumbent_metrics.brier:.3f} (tolerance {self.brier_tolerance})"
            )

        self.last_trained_at = now
        self.samples_at_last_train = n
        result = RetrainResult(
            status="promoted" if promote else "rejected",
            reason=reason,
            challenger_metrics=challenger_metrics,
            incumbent_metrics=incumbent_metrics,
            n_train=int(split),
            n_oos=int(n - split),
            engine=engine,
            trained_at=now.isoformat(),
        )
        if promote:
            self.previous = self.incumbent
            self.incumbent = model
            self.incumbent_meta = {
                "trained_at": now.isoformat(),
                "engine": engine,
                "oos": challenger_metrics.to_dict(),
                "samples": n,
            }
            applog.info("ai.retrain", f"model promoted: {reason}")
        else:
            applog.info("ai.retrain", f"challenger rejected: {reason}")
        self.history = (self.history + [result.to_dict()])[-50:]
        return result

    def rollback(self) -> bool:
        """Restore the previous model (one step). False when none retained."""
        if self.previous is None:
            return False
        self.incumbent, self.previous = self.previous, None
        applog.warning("ai.retrain", "model rolled back to previous incumbent")
        return True

    # ---- persistence (metadata + optional model files with backup) ----
    def save(self, models_dir: Path) -> dict[str, Any]:
        """Persist incumbent model + meta; prior files become ``.prev``."""
        models_dir.mkdir(parents=True, exist_ok=True)
        model_path = models_dir / "signal_model.joblib"
        meta_path = models_dir / "signal_model.meta.json"
        for path in (model_path, meta_path):
            if path.exists():
                path.replace(path.with_suffix(path.suffix + ".prev"))
        if self.incumbent is not None:
            try:
                import joblib

                joblib.dump(self.incumbent, model_path)
            except Exception:  # noqa: BLE001 - pickle fallback for numpy model
                model_path.write_bytes(pickle.dumps(self.incumbent))
        meta = {
            **self.incumbent_meta,
            "last_trained_at": self.last_trained_at.isoformat() if self.last_trained_at else None,
            "samples_at_last_train": self.samples_at_last_train,
            "history": self.history[-10:],
        }
        meta_path.write_text(json.dumps(meta, indent=2))
        return meta

    @staticmethod
    def restore_backup(models_dir: Path) -> bool:
        """Swap ``.prev`` model/meta back into place. False if no backup."""
        restored = False
        for name in ("signal_model.joblib", "signal_model.meta.json"):
            backup = models_dir / (name + ".prev")
            if backup.exists():
                backup.replace(models_dir / name)
                restored = True
        return restored


def telemetry_dataset(
    records: Sequence[dict[str, Any]], feature_names: Sequence[str]
) -> tuple[np.ndarray, np.ndarray, list[float]]:
    """Build (X, y, ts) from self-improve trade records with features.

    Label = 1 when the trade made money in R terms. Rows missing any
    feature are dropped -- imputation would invent telemetry.
    """
    rows, labels, stamps = [], [], []
    for rec in records:
        features = rec.get("features") or {}
        values = [features.get(name, rec.get(name)) for name in feature_names]
        if any(v is None or not math.isfinite(float(v)) for v in values):
            continue
        rows.append([float(v) for v in values])
        labels.append(1 if float(rec.get("r", 0.0)) > 0 else 0)
        ts = rec.get("ts")
        try:
            stamps.append(datetime.fromisoformat(ts).timestamp() if ts else float(len(stamps)))
        except (TypeError, ValueError):
            stamps.append(float(len(stamps)))
    if not rows:
        return np.empty((0, len(feature_names))), np.empty(0, dtype=int), []
    return np.array(rows), np.array(labels), stamps
