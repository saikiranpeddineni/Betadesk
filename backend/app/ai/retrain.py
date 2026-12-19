"""Scheduled ML retraining hook with out-of-sample promotion gates.

The existing ``SignalModel.train`` overwrites the live model in place --
fine for a manual retrain, unsafe for an automatic loop. This module is
the safe path:

* Train a *challenger* on accumulated telemetry/features with a strict
  time-based split (never shuffled: future bars must not leak into train).
* Score challenger and incumbent on the same held-out slice: AUC, Brier
  score and calibration error (ECE), for BOTH favourable classes
  (P(+1) and P(-1); for binary labels P(0) is the mirror class).
* Promote only if OOS AUC improves by a margin AND Brier does not worsen
  beyond tolerance AND calibration stays bounded, on both classes. The
  previous model *and its metadata* are retained for one-step rollback.
* Scheduling is a pure ``due()`` check (cadence + new-sample count + drift
  flag from the self-improvement loop); the caller decides when to run it
  (e.g. after the close), so retraining never blocks the trading tick.

Public API for the engine drift path::

    retrainer = MLRetrainer(feature_names=FEATURE_COLUMNS)
    result = retrainer.retrain_if_due(
        frames=frames, drift_requested=True,
        incumbent_predict=..., incumbent_predict_negative=...,
        models_dir=MODELS_DIR)
    if result.status == "promoted":
        retrainer.apply_to(signal_model)   # or reload from models_dir
    retrainer.rollback(models_dir=MODELS_DIR)  # restores model + meta

``retrainer.incumbent`` is the live champion, ``retrainer.challenger``
the most recently trained candidate (promoted or not).

Trainer: scikit-learn HistGradientBoosting when available (same family as
``SignalModel``), otherwise a numpy logistic regression fallback. Labels
may be binary (0/1) or the model's 3-class scheme (-1/0/1).

Persistence is atomic: model/meta are written to temp files in the target
directory and ``os.replace``-d into place, with the prior pair retained
as ``.prev``. ``MODEL_TRAIN_LOCK`` is shared with ``SignalModel.train``
so a manual train and a scheduled retrain cannot interleave writes.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import pickle
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from app.core.logging import applog

#: Shared by MLRetrainer and SignalModel.train (manual + scheduled paths
#: write the same files; they must never interleave).
MODEL_TRAIN_LOCK = threading.RLock()

MODEL_FILE = "signal_model.joblib"
META_FILE = "signal_model.meta.json"

#: Entry-time telemetry actually persisted on orders/trades (TradeRecord /
#: normalize_trade). Post-trade excursion fields (peak_r/mfe_r, mae_r,
#: capture_ratio) are deliberately excluded: they are only known after
#: exit and would leak the label. ``predicted_peak`` is a price level
#: (scale-dependent across symbols) so it is opt-in only.
PERSISTED_TELEMETRY_FEATURES: tuple[str, ...] = (
    "quality_multiplier",
    "ml_probability",
    "ai_confidence",
)

_TELEMETRY_ALIASES: dict[str, tuple[str, ...]] = {
    "quality_multiplier": ("quality_multiplier", "quality"),
    "quality": ("quality", "quality_multiplier"),
    "ml_probability": ("ml_probability",),
    "ai_confidence": ("ai_confidence", "confidence"),
    "confidence": ("confidence", "ai_confidence"),
}


def _finite_prob(value: Any) -> float:
    """Probability sanitiser: non-finite -> 0.5 (neutral), never 1.0.

    ``max(0.0, min(1.0, float('nan')))`` is 1.0, so naive clamping turned
    NaN model output into a perfect score in every metric below.
    """
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.5
    if not math.isfinite(out):
        return 0.5
    return max(0.0, min(1.0, out))


# ---------------------------------------------------------------------------
# Metrics (no sklearn dependency, so they are unit-testable anywhere)
# ---------------------------------------------------------------------------


def auc_score(y_true: Sequence[int], p: Sequence[float]) -> float:
    """Rank AUC with tie handling. 0.5 when only one class is present."""
    probs = [_finite_prob(v) for v in p]
    pairs = sorted(zip(probs, y_true, strict=True))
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
    return float(np.mean([(_finite_prob(pi) - float(yi)) ** 2
                          for yi, pi in zip(y_true, p, strict=True)]))


def calibration_error(y_true: Sequence[int], p: Sequence[float], bins: int = 10) -> float:
    """Expected calibration error: |predicted - observed| per bin, weighted."""
    if not len(y_true):
        return 1.0
    probs = [_finite_prob(v) for v in p]
    total = 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        idx = [i for i, pi in enumerate(probs) if lo <= pi < hi or (b == bins - 1 and pi == 1.0)]
        if not idx:
            continue
        mean_p = float(np.mean([probs[i] for i in idx]))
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
    probs = [_finite_prob(v) for v in p]
    return ModelMetrics(
        auc=round(auc_score(y, probs), 4),
        brier=round(brier_score(y, probs), 4),
        calibration_error=calibration_error(y, probs),
        n=len(y),
        base_rate=round(float(np.mean(y)) if y else 0.0, 4),
    )


def evaluate_class_probabilities(
    y: Sequence[int], p_class: Sequence[float], cls: int) -> ModelMetrics:
    """Public one-vs-rest metrics for an arbitrary class (e.g. -1)."""
    return _class_metrics(y, p_class, cls)


def _class_metrics(y: Sequence[int], p_class: Sequence[float], cls: int) -> ModelMetrics:
    """One-vs-rest metrics for an arbitrary class (e.g. -1)."""
    y_bin = [1 if int(v) == cls else 0 for v in y]
    probs = [_finite_prob(v) for v in p_class]
    return ModelMetrics(
        auc=round(auc_score(y_bin, probs), 4),
        brier=round(brier_score(y_bin, probs), 4),
        calibration_error=calibration_error(y_bin, probs),
        n=len(y_bin),
        base_rate=round(float(np.mean(y_bin)) if y_bin else 0.0, 4),
    )


# ---------------------------------------------------------------------------
# Fallback trainer (numpy logistic regression, one-vs-rest for 3-class)
# ---------------------------------------------------------------------------


class NumpyLogistic:
    """Standardised L2 logistic regression; predict_proba like sklearn.

    Binary labels keep the historical ``classes_ == [0, 1]`` shape;
    3-class labels (-1/0/1) train one-vs-rest heads so P(-1) is a real
    model output, not ``1 - P(+1)`` (which conflates chop with downside).
    """

    def __init__(self, lr: float = 0.1, epochs: int = 400, l2: float = 1.0) -> None:
        self.lr, self.epochs, self.l2 = lr, epochs, l2
        self.classes_ = np.array([0, 1])
        self._w: np.ndarray | None = None  # (n_classes, n_features) OvR heads
        self._b: np.ndarray | None = None
        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None

    def fit(self, X: np.ndarray, y: np.ndarray) -> NumpyLogistic:
        X = np.asarray(X, dtype=float)
        if X.ndim != 2 or not np.all(np.isfinite(X)):
            raise ValueError("NumpyLogistic.fit requires a finite 2-D feature matrix")
        y_arr = np.asarray(y)
        classes = np.unique(y_arr)
        if len(classes) < 2:
            raise ValueError("NumpyLogistic.fit requires at least two classes")
        self.classes_ = classes
        self._mean = X.mean(axis=0)
        self._std = X.std(axis=0)
        self._std[self._std == 0] = 1.0
        Z = (X - self._mean) / self._std
        heads = 1 if len(classes) == 2 else len(classes)
        W = np.zeros((heads, Z.shape[1]))
        b = np.zeros(heads)
        for h in range(heads):
            target_cls = classes[-1] if heads == 1 else classes[h]
            y_bin = (y_arr == target_cls).astype(float)
            w = np.zeros(Z.shape[1])
            bias = 0.0
            for _ in range(self.epochs):
                z = np.clip(Z @ w + bias, -30, 30)
                p = 1.0 / (1.0 + np.exp(-z))
                grad_w = Z.T @ (p - y_bin) / len(y_bin) + self.l2 * w / len(y_bin)
                grad_b = float(np.mean(p - y_bin))
                w -= self.lr * grad_w
                bias -= self.lr * grad_b
            W[h], b[h] = w, bias
        self._w, self._b = W, b
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if self._w is None or self._b is None:
            raise RuntimeError("NumpyLogistic is not fitted")
        X = np.asarray(X, dtype=float)
        if X.ndim != 2 or not np.all(np.isfinite(X)):
            raise ValueError("NumpyLogistic.predict_proba requires finite features")
        Z = (X - self._mean) / self._std
        p = 1.0 / (1.0 + np.exp(-np.clip(Z @ self._w.T + self._b, -30, 30)))
        if p.shape[1] == 1:  # binary head: P(classes_[1])
            return np.column_stack([1.0 - p[:, 0], p[:, 0]])
        totals = p.sum(axis=1, keepdims=True)
        totals[totals <= 0] = 1.0
        return p / totals


def _make_trainer(prefer_sklearn: bool = True) -> tuple[Any, str]:
    if prefer_sklearn:
        try:
            from sklearn.ensemble import HistGradientBoostingClassifier

            return (
                HistGradientBoostingClassifier(
                    max_iter=300, learning_rate=0.06, max_depth=6,
                    l2_regularization=1.0,
                    # early_stopping=True carves a *random* (shuffled)
                    # validation split out of the training slice, leaking
                    # future bars into the stopping decision and breaking
                    # the temporal split. Fixed iteration count instead.
                    early_stopping=False, random_state=42,
                ),
                "hist_gradient_boosting",
            )
        except Exception:  # noqa: BLE001 - fall back, never fail the loop
            pass
    return NumpyLogistic(), "numpy_logistic"


def _class_proba(model: Any, X: np.ndarray, cls: int) -> np.ndarray | None:
    """P(cls) from a fitted model, or None when the class is absent."""
    proba = np.asarray(model.predict_proba(X), dtype=float)
    if proba.ndim != 2 or proba.shape[0] != len(X):
        raise ValueError(f"predict_proba returned shape {proba.shape} for {len(X)} rows")
    proba = np.array([[_finite_prob(v) for v in row] for row in proba])
    classes = list(getattr(model, "classes_", [0, 1]))
    if cls in classes:
        return proba[:, classes.index(cls)]
    return None


def _positive_proba(model: Any, X: np.ndarray, positive_class: int = 1) -> np.ndarray:
    p = _class_proba(model, X, positive_class)
    if p is not None:
        return p
    # Binary fallback trained on (y == positive_class): classes are [0, 1].
    p = _class_proba(model, X, 1)
    return p if p is not None else np.full(len(X), 0.5)


# ---------------------------------------------------------------------------
# Atomic persistence helpers (shared semantics with SignalModel)
# ---------------------------------------------------------------------------


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write-temp-then-rename in the same directory (crash-safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def atomic_copy(src: Path, dst: Path) -> None:
    atomic_write_bytes(dst, src.read_bytes())


def _dump_model_atomic(model: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    os.close(fd)
    try:
        try:
            import joblib

            joblib.dump(model, tmp)
        except Exception:  # noqa: BLE001 - pickle fallback for numpy model
            Path(tmp).write_bytes(pickle.dumps(model))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------------------
# Retrainer with promotion gate + rollback
# ---------------------------------------------------------------------------


@dataclass
class RetrainResult:
    status: str  # promoted | rejected | insufficient_data | not_due
    reason: str = ""
    challenger_metrics: ModelMetrics | None = None
    incumbent_metrics: ModelMetrics | None = None
    challenger_metrics_negative: ModelMetrics | None = None
    incumbent_metrics_negative: ModelMetrics | None = None
    n_train: int = 0
    n_oos: int = 0
    engine: str = ""
    trained_at: str = ""
    feature_names: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "challenger": self.challenger_metrics.to_dict() if self.challenger_metrics else None,
            "incumbent": self.incumbent_metrics.to_dict() if self.incumbent_metrics else None,
            "challenger_negative": (
                self.challenger_metrics_negative.to_dict()
                if self.challenger_metrics_negative else None),
            "incumbent_negative": (
                self.incumbent_metrics_negative.to_dict()
                if self.incumbent_metrics_negative else None),
            "n_train": self.n_train,
            "n_oos": self.n_oos,
            "engine": self.engine,
            "trained_at": self.trained_at,
            "features": list(self.feature_names),
        }


@dataclass
class MLRetrainer:
    """Champion/challenger for the ML model, mirroring the parameter loop."""

    min_samples: int = 400
    min_oos_samples: int = 100
    auc_margin: float = 0.01
    brier_tolerance: float = 0.01
    calibration_max: float = 0.15
    calibration_tolerance: float = 0.05
    auc_floor: float = 0.55
    cadence_hours: float = 24.0 * 7
    min_new_samples: int = 200
    prefer_sklearn: bool = True
    positive_class: int = 1
    negative_class: int = -1
    feature_names: Sequence[str] | None = None

    incumbent: Any = None  # fitted model with predict_proba, or None
    challenger: Any = None  # most recently trained candidate, promoted or not
    previous: Any = None  # retained for rollback
    incumbent_meta: dict[str, Any] = field(default_factory=dict)
    challenger_meta: dict[str, Any] = field(default_factory=dict)
    previous_meta: dict[str, Any] = field(default_factory=dict)
    last_trained_at: datetime | None = None
    samples_at_last_train: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    #: Shared with SignalModel.train; injectable for tests/isolation.
    train_lock: threading.RLock = field(default_factory=lambda: MODEL_TRAIN_LOCK)

    # ---- scheduling ----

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

    # ---- dataset builders for the engine drift path ----

    def _dataset_from_frames(
        self, frames: Mapping[str, Any], horizon_bars: int, threshold_pct: float,
    ) -> tuple[np.ndarray, np.ndarray, list[float], list[str]]:
        from app.ai.features import FEATURE_COLUMNS, build_training_set

        xs, ys, stamps = [], [], []
        for _symbol, df in frames.items():
            if df is None or getattr(df, "empty", True):
                continue
            X, y = build_training_set(df.sort_index(), horizon_bars, threshold_pct)
            if len(X) > 100:
                xs.append(X.to_numpy(dtype=float))
                ys.append(y.to_numpy())
                stamps.extend(
                    ts.timestamp() if hasattr(ts, "timestamp") else float(i)
                    for i, ts in enumerate(X.index))
        if not xs:
            return np.empty((0, len(FEATURE_COLUMNS))), np.empty(0, dtype=int), [], list(FEATURE_COLUMNS)
        return np.vstack(xs), np.concatenate(ys), stamps, list(FEATURE_COLUMNS)

    def retrain_if_due(
        self,
        *,
        frames: Mapping[str, Any] | None = None,
        records: Sequence[Any] | None = None,
        X: Sequence[Sequence[float]] | np.ndarray | None = None,
        y: Sequence[int] | None = None,
        timestamps: Sequence[datetime | float] | None = None,
        feature_names: Sequence[str] | None = None,
        drift_requested: bool = False,
        now: datetime | None = None,
        incumbent_predict: Callable[[np.ndarray], Sequence[float]] | None = None,
        incumbent_predict_negative: Callable[[np.ndarray], Sequence[float]] | None = None,
        models_dir: Path | None = None,
        horizon_bars: int = 15,
        threshold_pct: float = 0.10,
    ) -> RetrainResult:
        """Engine-facing entry point: build dataset, check ``due``, retrain.

        Exactly one of ``frames`` (bar frames -> FEATURE_COLUMNS dataset,
        SignalModel-compatible), ``records`` (persisted trade telemetry ->
        :func:`telemetry_dataset`), or explicit ``X``/``y`` is used, in
        that priority order. On promotion with ``models_dir`` set, the
        new incumbent is persisted atomically (prior pair -> ``.prev``).
        """
        now = now or datetime.now(UTC)
        names: list[str] = list(feature_names or self.feature_names or [])
        ts: Sequence[datetime | float] | None = timestamps
        if frames is not None:
            X_arr, y_arr, stamps, names = self._dataset_from_frames(
                frames, horizon_bars, threshold_pct)
            ts = stamps
        elif records is not None:
            names = names or list(PERSISTED_TELEMETRY_FEATURES)
            X_arr, y_arr, stamps = telemetry_dataset(records, names)
            ts = stamps
        elif X is not None and y is not None:
            X_arr, y_arr = np.asarray(X, dtype=float), np.asarray(y)
        else:
            return RetrainResult("insufficient_data",
                                 "retrain_if_due needs frames, records, or X/y",
                                 feature_names=names)
        total = int(len(y_arr))
        if not self.due(now=now, total_samples=total, drift_requested=drift_requested):
            return RetrainResult(
                "not_due",
                f"{total} samples; cadence/new-sample/drift gate not met",
                feature_names=names)
        result = self.retrain(
            X_arr, y_arr, timestamps=ts,
            incumbent_predict=incumbent_predict,
            incumbent_predict_negative=incumbent_predict_negative,
            now=now, feature_names=names or None)
        if result.status == "promoted" and models_dir is not None:
            self.save(models_dir)
        return result

    # ---- core challenger training ----

    def retrain(
        self,
        X: Sequence[Sequence[float]] | np.ndarray,
        y: Sequence[int],
        timestamps: Sequence[datetime | float] | None = None,
        incumbent_predict: Callable[[np.ndarray], Sequence[float]] | None = None,
        incumbent_predict_negative: Callable[[np.ndarray], Sequence[float]] | None = None,
        now: datetime | None = None,
        feature_names: Sequence[str] | None = None,
    ) -> RetrainResult:
        """Train a challenger on the early slice, judge it on the late slice.

        ``incumbent_predict`` / ``incumbent_predict_negative`` let the
        caller score the live model (e.g. ``SignalModel``) for P(+1) /
        P(-1) without handing over ownership; when omitted the stored
        incumbent model is used, and with neither, the challenger must
        clear absolute gates on both classes (AUC floor, Brier no worse
        than the base rate, bounded calibration). Promotion swaps
        ``self.incumbent`` and retains the old model + meta in
        ``self.previous`` / ``self.previous_meta`` for :meth:`rollback`.
        The candidate is always exposed as ``self.challenger``.
        """
        with self.train_lock:
            return self._retrain_locked(
                X, y, timestamps, incumbent_predict,
                incumbent_predict_negative, now, feature_names)

    def _retrain_locked(self, X, y, timestamps, incumbent_predict,
                        incumbent_predict_negative, now, feature_names) -> RetrainResult:
        now = now or datetime.now(UTC)
        names = list(feature_names or self.feature_names or [])
        X_arr = np.asarray(X, dtype=float)
        y_arr = np.asarray(y)
        if X_arr.ndim != 2 or len(X_arr) != len(y_arr):
            return RetrainResult("insufficient_data", "X/y shape mismatch", feature_names=names)
        if names and X_arr.shape[1] != len(names):
            return RetrainResult(
                "insufficient_data",
                f"feature_names has {len(names)} entries for {X_arr.shape[1]} columns",
                feature_names=names)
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
            return RetrainResult("insufficient_data", f"{n} samples < {self.min_samples}",
                                 feature_names=names)
        split = max(int(n * 0.7), n - max(self.min_oos_samples, int(n * 0.3)))
        split = min(split, n - self.min_oos_samples)
        if split < 50:
            return RetrainResult("insufficient_data", "training slice too small",
                                 feature_names=names)
        X_train, X_oos = X_arr[:split], X_arr[split:]
        y_train, y_oos = y_arr[:split], y_arr[split:]
        # Negative class: -1 in the 3-class scheme; 0 for binary labels.
        neg_cls = self.negative_class if self.negative_class in set(
            int(v) for v in y_arr) else 0
        y_oos_bin = [1 if int(v) == self.positive_class else 0 for v in y_oos]
        if len(set(y_oos_bin)) < 2 or len(set(int(v) for v in y_train)) < 2:
            return RetrainResult("insufficient_data", "single-class slice; cannot validate",
                                 feature_names=names)
        if len({1 if int(v) == neg_cls else 0 for v in y_oos}) < 2:
            return RetrainResult("insufficient_data",
                                 "no negative-class examples in OOS slice; cannot validate P(-1)",
                                 feature_names=names)

        model, engine = _make_trainer(self.prefer_sklearn)
        model.fit(X_train, y_train)
        self.challenger = model
        p_pos = _positive_proba(model, X_oos, self.positive_class)
        p_neg = _class_proba(model, X_oos, neg_cls)
        if p_neg is None:
            if neg_cls == 0:  # binary head: P(0) is the exact mirror
                p_neg = 1.0 - p_pos
            else:
                return RetrainResult(
                    "insufficient_data",
                    "challenger has no negative-class head; cannot validate P(-1)",
                    feature_names=names)
        challenger_metrics = evaluate_probabilities(y_oos_bin, p_pos)
        challenger_neg = _class_metrics(y_oos, p_neg, neg_cls)

        incumbent_metrics: ModelMetrics | None = None
        incumbent_neg: ModelMetrics | None = None
        if incumbent_predict is not None:
            incumbent_metrics = evaluate_probabilities(y_oos_bin, incumbent_predict(X_oos))
            if incumbent_predict_negative is not None:
                incumbent_neg = _class_metrics(
                    y_oos, incumbent_predict_negative(X_oos), neg_cls)
        elif self.incumbent is not None:
            incumbent_metrics = evaluate_probabilities(
                y_oos_bin, _positive_proba(self.incumbent, X_oos, self.positive_class))
            inc_p_neg = _class_proba(self.incumbent, X_oos, neg_cls)
            if inc_p_neg is not None:
                incumbent_neg = _class_metrics(y_oos, inc_p_neg, neg_cls)

        def _absolute_ok(m: ModelMetrics) -> bool:
            # Brier of always predicting the base rate: base*(1-base).
            base_brier = m.base_rate * (1.0 - m.base_rate)
            return (m.auc > self.auc_floor
                    and m.brier <= base_brier + self.brier_tolerance
                    and m.calibration_error <= self.calibration_max)

        def _relative_ok(ch: ModelMetrics, inc: ModelMetrics) -> bool:
            return (ch.auc >= inc.auc + self.auc_margin
                    and ch.brier <= inc.brier + self.brier_tolerance
                    and ch.calibration_error <= min(
                        self.calibration_max, inc.calibration_error + self.calibration_tolerance))

        if incumbent_metrics is None:
            promote = _absolute_ok(challenger_metrics) and _absolute_ok(challenger_neg)
            reason = (
                f"no incumbent; OOS AUC +1 {challenger_metrics.auc:.3f} / "
                f"-1 {challenger_neg.auc:.3f} vs {self.auc_floor} floor, "
                f"Brier +1 {challenger_metrics.brier:.3f} / -1 {challenger_neg.brier:.3f} "
                f"vs base rate, ECE +1 {challenger_metrics.calibration_error:.3f} / "
                f"-1 {challenger_neg.calibration_error:.3f} vs {self.calibration_max}")
        else:
            pos_ok = _relative_ok(challenger_metrics, incumbent_metrics)
            # Without an incumbent P(-1) scorer the challenger negative
            # head must still clear the absolute gate.
            neg_ok = (_relative_ok(challenger_neg, incumbent_neg)
                      if incumbent_neg is not None else _absolute_ok(challenger_neg))
            promote = pos_ok and neg_ok
            reason = (
                f"OOS AUC +1 {challenger_metrics.auc:.3f} vs incumbent "
                f"{incumbent_metrics.auc:.3f} (margin {self.auc_margin}), "
                f"Brier +1 {challenger_metrics.brier:.3f} vs {incumbent_metrics.brier:.3f}, "
                f"ECE +1 {challenger_metrics.calibration_error:.3f} vs "
                f"{incumbent_metrics.calibration_error:.3f}; "
                f"AUC -1 {challenger_neg.auc:.3f}"
                + (f" vs incumbent {incumbent_neg.auc:.3f}" if incumbent_neg else " (absolute gate)")
                + f", Brier -1 {challenger_neg.brier:.3f}, "
                f"ECE -1 {challenger_neg.calibration_error:.3f}")

        self.last_trained_at = now
        self.samples_at_last_train = n
        result = RetrainResult(
            status="promoted" if promote else "rejected",
            reason=reason,
            challenger_metrics=challenger_metrics,
            incumbent_metrics=incumbent_metrics,
            challenger_metrics_negative=challenger_neg,
            incumbent_metrics_negative=incumbent_neg,
            n_train=int(split),
            n_oos=int(n - split),
            engine=engine,
            trained_at=now.isoformat(),
            feature_names=names,
        )
        self.challenger_meta = {
            "trained_at": now.isoformat(),
            "engine": engine,
            "features": names,
            "samples": n,
            "validation_auc": challenger_metrics.auc,
            "validation_auc_negative": challenger_neg.auc,
            "validation_brier": challenger_metrics.brier,
            "validation_brier_negative": challenger_neg.brier,
            "oos": challenger_metrics.to_dict(),
            "oos_negative": challenger_neg.to_dict(),
        }
        if promote:
            self.previous = self.incumbent
            self.previous_meta = dict(self.incumbent_meta)
            self.incumbent = model
            self.incumbent_meta = dict(self.challenger_meta)
            if names:
                self.feature_names = names
            applog.info("ai.retrain", f"model promoted: {reason}")
        else:
            applog.info("ai.retrain", f"challenger rejected: {reason}")
        self.history = (self.history + [result.to_dict()])[-50:]
        return result

    def apply_to(self, signal_model: Any) -> bool:
        """Install the incumbent into a live SignalModel if compatible.

        Returns False (leaving the live model untouched) when there is no
        incumbent or its feature contract does not match the signal
        model's FEATURE_COLUMNS.
        """
        if self.incumbent is None:
            return False
        from app.ai.features import FEATURE_COLUMNS

        features = list(self.incumbent_meta.get("features") or self.feature_names or [])
        if features != list(FEATURE_COLUMNS):
            applog.warning(
                "ai.retrain",
                f"incumbent features {features} do not match SignalModel "
                f"contract; not applying to live model")
            return False
        with self.train_lock:
            signal_model._model = self.incumbent
            signal_model.meta = dict(self.incumbent_meta)
        return True

    def rollback(self, models_dir: Path | None = None) -> bool:
        """Restore the previous model AND metadata (one step).

        With ``models_dir``, the on-disk ``.prev`` pair is restored too.
        False when nothing is retained.
        """
        with self.train_lock:
            restored = False
            if self.previous is not None:
                self.incumbent, self.previous = self.previous, None
                self.incumbent_meta, self.previous_meta = dict(self.previous_meta), {}
                restored = True
            if models_dir is not None and self.restore_backup(models_dir):
                restored = True
            if restored:
                applog.warning("ai.retrain", "model rolled back to previous incumbent")
            return restored

    # ---- persistence (atomic; prior pair retained as .prev) ----
    def save(self, models_dir: Path) -> dict[str, Any]:
        """Persist incumbent model + meta; prior files become ``.prev``.

        Refuses to run with no incumbent: the old implementation moved
        the live model to ``.prev`` and wrote meta only, deleting the
        serving model.
        """
        if self.incumbent is None:
            raise ValueError("MLRetrainer.save called with no incumbent model")
        with self.train_lock:
            models_dir.mkdir(parents=True, exist_ok=True)
            model_path = models_dir / MODEL_FILE
            meta_path = models_dir / META_FILE
            for path in (model_path, meta_path):
                if path.exists():
                    atomic_copy(path, path.with_name(path.name + ".prev"))
            _dump_model_atomic(self.incumbent, model_path)
            features = list(self.incumbent_meta.get("features")
                            or self.feature_names or [])
            meta = {
                **self.incumbent_meta,
                "features": features,
                "validation_auc": self.incumbent_meta.get(
                    "validation_auc",
                    (self.incumbent_meta.get("oos") or {}).get("auc")),
                "last_trained_at": self.last_trained_at.isoformat() if self.last_trained_at else None,
                "samples_at_last_train": self.samples_at_last_train,
                "history": self.history[-10:],
            }
            atomic_write_bytes(meta_path, json.dumps(meta, indent=2).encode())
            return meta

    @staticmethod
    def restore_backup(models_dir: Path) -> bool:
        """Restore the ``.prev`` model/meta pair. False if incomplete.

        Both files must exist (a mixed model/meta pair is worse than
        none) and the backup is copied, not moved, so restore is
        idempotent and the backup survives for inspection.
        """
        backups = [(models_dir / (name + ".prev"), models_dir / name)
                   for name in (MODEL_FILE, META_FILE)]
        if not all(src.exists() for src, _ in backups):
            return False
        with MODEL_TRAIN_LOCK:
            for src, dst in backups:
                atomic_copy(src, dst)
        return True


def _record_get(rec: Any, *names: str) -> Any:
    for name in names:
        if isinstance(rec, Mapping):
            if rec.get(name) is not None:
                return rec.get(name)
        elif getattr(rec, name, None) is not None:
            return getattr(rec, name)
    return None


def telemetry_dataset(
    records: Sequence[Any],
    feature_names: Sequence[str] | None = None,
) -> tuple[np.ndarray, np.ndarray, list[float]]:
    """Build (X, y, ts) from persisted trade telemetry records.

    Works with what the engine actually persists: TradeRecord objects,
    DB dicts, or ``normalize_trade`` rows. Default features are
    :data:`PERSISTED_TELEMETRY_FEATURES` (entry-time fields present on
    orders/trades); aliases (``quality`` <-> ``quality_multiplier``,
    ``confidence`` <-> ``ai_confidence``) and a nested ``features`` dict
    are honoured. Label = 1 when the trade made money in R terms
    (``r_multiple`` / ``r`` / ``realized_r``); rows without a finite R
    or any requested feature are dropped -- imputation would invent
    telemetry, and a missing R must not fabricate a losing label.
    """
    names = list(feature_names or PERSISTED_TELEMETRY_FEATURES)
    rows, labels, stamps = [], [], []
    for rec in records:
        r_raw = _record_get(rec, "r_multiple", "r", "realized_r")
        try:
            r_val = float(r_raw) if r_raw is not None else float("nan")
        except (TypeError, ValueError):
            continue
        if not math.isfinite(r_val):
            continue
        nested = _record_get(rec, "features")
        if not isinstance(nested, Mapping):
            nested = {}
        values: list[float] = []
        for name in names:
            raw = None
            for alias in _TELEMETRY_ALIASES.get(name, (name,)):
                raw = nested.get(alias, _record_get(rec, alias))
                if raw is not None:
                    break
            try:
                val = float(raw) if raw is not None and not isinstance(raw, bool) else float("nan")
            except (TypeError, ValueError):
                val = float("nan")
            if not math.isfinite(val):
                break
            values.append(val)
        else:
            rows.append(values)
            labels.append(1 if r_val > 0 else 0)
            ts = _record_get(rec, "exit_at", "closed_at", "entry_at", "opened_at", "ts")
            try:
                if isinstance(ts, datetime):
                    stamps.append(ts.timestamp())
                elif isinstance(ts, (int, float)) and math.isfinite(float(ts)):
                    stamps.append(float(ts))
                elif ts:
                    stamps.append(
                        datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp())
                else:
                    stamps.append(float(len(stamps)))
            except (TypeError, ValueError):
                stamps.append(float(len(stamps)))
    if not rows:
        return np.empty((0, len(names))), np.empty(0, dtype=int), []
    return np.array(rows), np.array(labels), stamps


# =============================================================================
# [MODIFIED 2026-12-19]: Deflated Sharpe Ratio, Purged Walk-Forward & Meta-Labeler
# ORIGINAL INTENT: MLRetrainer only evaluated a single chronological holdout and
# 3-class probabilities; the live model achieved OvR AUC 0.60-0.67 from volatility
# while live directional AUC collapsed to 0.4331, and 633 fixed-universe backtests
# lacked multiple-testing correction.
# REASON FOR CHANGE: Add Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (DSR),
# purged/embargoed walk-forward splits, and a binary meta-labeling evaluator
# P(net_R > 0 | entry context) gated by OOS AUC >= 0.55 and DSR >= 0.95.
# SAFE ROLLBACK: Strictly additive helpers; existing MLRetrainer API unchanged.
# -----------------------------------------------------------------------------
# [NEW CODE]:
_EULER_GAMMA = 0.5772156649015329


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam approximation for inverse standard normal CDF (no scipy dependency)."""
    p = min(max(float(p), 1e-12), 1.0 - 1e-12)
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0)
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r) + 1.0)


def deflated_sharpe_ratio(
    returns: Sequence[float],
    n_trials: int = 1,
    benchmark_sr: float = 0.0,
) -> float | None:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio probability in [0, 1].

    Uses unannualized per-period returns (e.g. daily returns or trade R-multiples).
    Returns None when fewer than 5 finite observations or zero variance.
    """
    arr = np.asarray([float(x) for x in returns if x is not None and math.isfinite(float(x))], dtype=float)
    n = len(arr)
    if n < 5:
        return None
    std = float(arr.std(ddof=1))
    if std <= 1e-12:
        return None
    mean = float(arr.mean())
    sr = mean / std
    z = (arr - mean) / std
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))  # non-excess kurtosis (normal = 3)
    # Expected max SR under null across n_trials independent strategies (SR variance scaled by 1/(n-1))
    trials = max(1, int(n_trials))
    if trials > 1:
        sr_std = math.sqrt(1.0 / max(1, n - 1))
        e_max = sr_std * (
            (1.0 - _EULER_GAMMA) * _norm_ppf(1.0 - 1.0 / trials)
            + _EULER_GAMMA * _norm_ppf(1.0 - 1.0 / (trials * math.e))
        )
        sr_star = max(float(benchmark_sr), e_max)
    else:
        sr_star = float(benchmark_sr)
    denom_sq = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2)
    if denom_sq <= 1e-12:
        return None
    stat = ((sr - sr_star) * math.sqrt(n - 1)) / math.sqrt(denom_sq)
    return round(float(_norm_cdf(stat)), 4)


def purged_walk_forward_splits(
    timestamps: Sequence[float],
    label_ends: Sequence[float] | None = None,
    n_splits: int = 5,
    embargo: int = 5,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Chronological walk-forward folds with purge of overlapping labels and embargo gap."""
    n = len(timestamps)
    splits = max(1, int(n_splits))
    if n < splits + 2:
        return []
    ts_arr = np.asarray(timestamps, dtype=float)
    end_arr = np.asarray(label_ends if label_ends is not None else timestamps, dtype=float)
    order = np.argsort(ts_arr, kind="mergesort")
    fold_size = max(1, n // (splits + 1))
    emb = max(0, int(embargo))
    out: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(splits):
        val_start_pos = (k + 1) * fold_size
        val_end_pos = n if k == splits - 1 else min(n, val_start_pos + fold_size)
        if val_start_pos >= n or val_end_pos <= val_start_pos:
            break
        val_idx = order[val_start_pos:val_end_pos]
        val_min_ts = float(ts_arr[val_idx].min())
        train_candidates = order[: max(0, val_start_pos - emb)]
        # Purge any train observation whose label window overlaps validation start.
        train_idx = np.asarray([i for i in train_candidates if float(end_arr[i]) < val_min_ts], dtype=int)
        if len(train_idx) >= 5 and len(val_idx) >= 2:
            out.append((train_idx, val_idx))
    return out


def evaluate_meta_labeler(
    records: Sequence[Any],
    feature_names: Sequence[str] | None = None,
    n_splits: int = 4,
    embargo: int = 3,
    min_samples: int = 40,
    n_trials: int = 1,
) -> dict[str, Any]:
    """Evaluate a binary meta-labeler P(net_R > 0 | entry telemetry) via purged walk-forward.

    Never mutates live models; returns honest OOS AUC, Brier score, simulated R DSR,
    and `promotion_eligible` (requires OOS AUC >= 0.55, Brier < 0.25, DSR >= 0.95).
    """
    X, y, ts = telemetry_dataset(records, feature_names=feature_names)
    if len(X) < min_samples or len(set(y.tolist())) < 2:
        return {
            "status": "insufficient_samples",
            "samples": int(len(X)),
            "oos_auc": None,
            "brier": None,
            "dsr": None,
            "promotion_eligible": False,
        }
    splits = purged_walk_forward_splits(ts, n_splits=n_splits, embargo=embargo)
    if not splits:
        return {
            "status": "insufficient_folds",
            "samples": int(len(X)),
            "oos_auc": None,
            "brier": None,
            "dsr": None,
            "promotion_eligible": False,
        }
    oos_y: list[int] = []
    oos_p: list[float] = []
    for train_idx, val_idx in splits:
        y_tr = y[train_idx]
        if len(set(y_tr.tolist())) < 2:
            continue
        model = NumpyLogistic(l2=2.0).fit(X[train_idx], y_tr)
        probs = model.predict_proba(X[val_idx])[:, 1]
        oos_y.extend(int(v) for v in y[val_idx].tolist())
        oos_p.extend(_finite_prob(v) for v in probs.tolist())
    if len(oos_y) < 10 or len(set(oos_y)) < 2:
        return {
            "status": "degenerate_oos",
            "samples": int(len(X)),
            "oos_samples": int(len(oos_y)),
            "oos_auc": None,
            "brier": None,
            "dsr": None,
            "promotion_eligible": False,
        }
    auc = round(float(auc_score(oos_y, oos_p)), 4)
    brier = round(float(brier_score(oos_y, oos_p)), 4)
    # Probability-weighted signed unit edge proxy for DSR check (avoids leaking unstored sizing).
    edge_series = [
        (1.0 if yt == 1 else -1.0) * max(0.0, (pr - 0.5) * 2.0)
        for yt, pr in zip(oos_y, oos_p, strict=True)
    ]
    dsr = deflated_sharpe_ratio(edge_series, n_trials=n_trials)
    eligible = bool(auc >= 0.55 and brier < 0.25 and (dsr is not None and dsr >= 0.95))
    return {
        "status": "evaluated",
        "samples": int(len(X)),
        "oos_samples": int(len(oos_y)),
        "folds": len(splits),
        "oos_auc": auc,
        "brier": brier,
        "dsr": dsr,
        "promotion_eligible": eligible,
    }
# =============================================================================
