"""ML signal model.

A gradient-boosted classifier estimates the probability that price rises by
more than a cost-adjusted threshold over the next N bars. The AI signal
pipeline uses this probability to gate strategy signals (longs need high
p_up, shorts need low p_up).

Until a model has been trained, a transparent momentum-flavored heuristic
provides the same interface -- clearly labeled so the UI can say so.
Training runs locally on any data the platform can fetch; models persist to
data/models/ via joblib.
"""

from __future__ import annotations

import json
import math
import threading
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from app.ai.features import FEATURE_COLUMNS, build_training_set
from app.core.domain import SignalAction
from app.core.logging import applog

MODEL_FILE = "signal_model.joblib"
META_FILE = "signal_model.meta.json"


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


class SignalModel:
    def __init__(self, models_dir: Path) -> None:
        self.models_dir = models_dir
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self._model = None
        self.meta: dict = {}
        self._load()

    # ---- persistence ----

    def _load(self) -> None:
        model_path = self.models_dir / MODEL_FILE
        meta_path = self.models_dir / META_FILE
        if model_path.exists() and meta_path.exists():
            try:
                import joblib

                candidate = joblib.load(model_path)
                meta = json.loads(meta_path.read_text())
                if not isinstance(meta, dict):
                    applog.error("ai.model", "Stored model meta is not an object -- ignoring it")
                    return
                expected = list(meta.get("features") or [])
                # Feature contract is enforced, not advisory: a model
                # whose meta omits the feature list (legacy/manual copy)
                # cannot be proven to match this build's columns, and
                # silently serving it is train/serve skew.
                if expected != FEATURE_COLUMNS:
                    applog.error(
                        "ai.model",
                        f"Stored model was trained on {len(expected)} features but this build "
                        f"computes {len(FEATURE_COLUMNS)} -- ignoring it until retrained "
                        f"(heuristic gate stays active)",
                    )
                    self.meta = {"stale": True, "reason": "feature-set mismatch", **{
                        k: v for k, v in meta.items() if k != "features"}}
                    return
                if not (hasattr(candidate, "predict_proba") and hasattr(candidate, "classes_")):
                    applog.error("ai.model", "Stored model lacks predict_proba/classes_ -- ignoring it")
                    return
                classes = [int(c) for c in candidate.classes_]
                if 1 not in classes or not set(classes).issubset({-1, 0, 1}):
                    applog.error(
                        "ai.model",
                        f"Stored model classes {classes} are not the -1/0/1 "
                        f"(or legacy 0/1) label scheme -- ignoring it")
                    return
                n_in = getattr(candidate, "n_features_in_", None)
                if n_in is not None and int(n_in) != len(FEATURE_COLUMNS):
                    applog.error(
                        "ai.model",
                        f"Stored model expects {n_in} features, contract is "
                        f"{len(FEATURE_COLUMNS)} -- ignoring it")
                    return
                self._model = candidate
                self.meta = meta
                applog.info("ai.model", f"Loaded trained model ({self.meta.get('trained_at', '?')})")
            except Exception as exc:  # noqa: BLE001
                applog.error("ai.model", f"Failed to load model: {exc}")
                self._model = None
                self.meta = {}

    @property
    def train_lock(self) -> threading.RLock:
        """Lock shared with MLRetrainer: manual and scheduled training
        write the same model files and must never interleave."""
        from app.ai.retrain import MODEL_TRAIN_LOCK

        return MODEL_TRAIN_LOCK

    @property
    def is_trained(self) -> bool:
        return self._model is not None

    def info(self) -> dict:
        return {
            "trained": self.is_trained,
            "engine": "gradient_boosting" if self.is_trained else "heuristic",
            **self.meta,
        }

    @staticmethod
    def _valid_features(features: pd.Series | None) -> bool:
        """All contract features present and finite (inf is not finite)."""
        if features is None:
            return False
        try:
            values = features[FEATURE_COLUMNS].to_numpy(dtype=float)
        except (KeyError, TypeError, ValueError):
            return False
        return bool(np.all(np.isfinite(values)))

    @staticmethod
    def _calibrate(p: float, n_classes: int) -> float:
        """Clamp + shrink raw tree probabilities toward uniform.

        HistGradientBoosting probabilities are notoriously overconfident;
        a raw 0.97 from 300 trees is not a 97% hit rate. Shrinking 15%
        toward uniform keeps ranking/threshold behavior while stopping
        the gate treating model output as calibrated certainty.
        """
        if not math.isfinite(p):
            return 0.0
        p = max(0.0, min(1.0, p))
        uniform = 1.0 / max(2, n_classes)
        return 0.85 * p + 0.15 * uniform

    def _proba(self, features: pd.Series) -> np.ndarray | None:
        """Model probabilities with a hard feature-contract check."""
        try:
            x = features[FEATURE_COLUMNS].to_numpy(dtype=float).reshape(1, -1)
            probas = np.asarray(self._model.predict_proba(x)[0], dtype=float)
        except Exception as exc:  # noqa: BLE001
            applog.error("ai.model", f"Inference failed -- falling back to heuristic: {exc}")
            self._model = None
            return None
        if probas.ndim != 1 or not np.all(np.isfinite(probas)) or probas.sum() <= 0:
            applog.error("ai.model", "Inference returned non-finite probabilities -- failing closed")
            self._model = None
            return None
        clipped = np.clip(probas, 0.0, 1.0)
        total = float(clipped.sum())
        if not math.isfinite(total) or total <= 0:
            self._model = None
            return None
        # Normalise once here so p_up and score_action read the same
        # distribution (p_up used the raw row, score_action normalised).
        return clipped / total

    # ---- inference ----

    @staticmethod
    def _heuristic_p_up(f: pd.Series) -> float:
        """Momentum-flavored logistic score used before any model is trained."""

        z = (
            0.9 * math.tanh(float(f["ret_5"]) * 300.0)
            + 0.7 * math.tanh(float(f["ret_15"]) * 200.0)
            + 0.5 * math.tanh(float(f["macd_hist_norm"]) * 1.5)
            + 0.4 * max(-1.0, min(1.0, (float(f["rsi14"]) - 50.0) / 30.0))
            + 0.3 * max(-1.0, min(1.0, float(f["vwap_dist_pct"]) / 0.5))
        )

        # Add structural trend bias using VWAP distance to survive extended hours chop
        vwap_dist = float(f.get("vwap_dist_pct", 0.0))
        if vwap_dist > 2.5:
            # Stock is >2.5% above VWAP (massive structural runner)
            z += 2.0  # Strongly dampen counter-trend shorts
        elif vwap_dist < -2.5:
            # Stock is >2.5% below VWAP (massive structural dumper)
            z -= 2.0  # Strongly dampen counter-trend longs

        return max(0.02, min(0.98, _sigmoid(z)))

    def p_up(self, features: pd.Series) -> float:
        """Probability of a favorable upward move for the latest bar.

        Invalid/missing features return 0.0 (fail closed), matching
        score_action; this used to raise KeyError or return NaN.
        """
        if not self._valid_features(features):
            return 0.0
        if self.is_trained:
            probas = self._proba(features)
            if probas is None:
                # Corrupt inference fails closed, matching score_action;
                # the heuristic must not silently rescue a broken model.
                return 0.0
            classes = list(self._model.classes_)
            if 1 in classes:
                return self._calibrate(float(probas[classes.index(1)]), len(classes))
            return 0.0
        return self._heuristic_p_up(features)

    def class_probabilities(self, X, cls: int) -> np.ndarray:
        """Batch P(cls) for a FEATURE_COLUMNS matrix (retrainer incumbent
        scoring). Heuristic fallback: P(+1) from the heuristic, P(-1)
        mirrored, P(0) the remainder -- clearly an approximation, used
        only until a trained model exists. Non-finite rows score 0.5.
        """
        arr = np.asarray(X, dtype=float)
        if arr.ndim != 2 or arr.shape[1] != len(FEATURE_COLUMNS):
            raise ValueError(
                f"expected (n, {len(FEATURE_COLUMNS)}) feature matrix, got {arr.shape}")
        if self.is_trained:
            try:
                probas = np.asarray(self._model.predict_proba(arr), dtype=float)
            except Exception as exc:  # noqa: BLE001
                applog.error("ai.model", f"Batch inference failed: {exc}")
                return np.full(len(arr), 0.5)
            classes = [int(c) for c in self._model.classes_]
            if cls not in classes or probas.ndim != 2:
                return np.full(len(arr), 0.5)
            col = probas[:, classes.index(cls)]
            return np.where(np.isfinite(col), np.clip(col, 0.0, 1.0), 0.5)
        p_up = np.array([
            self._heuristic_p_up(pd.Series(row, index=FEATURE_COLUMNS))
            if np.all(np.isfinite(row)) else 0.5
            for row in arr
        ])
        if cls == 1:
            return p_up
        if cls == -1:
            return 1.0 - p_up
        return np.full(len(arr), 0.5)

    def score_action(self, features: pd.Series | None, action: SignalAction) -> float:
        """Probability the move is favorable for the proposed action."""
        if action not in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            return 0.0  # heuristic path used to score EXIT as a long
        if not self._valid_features(features):
            return 0.0  # fail closed: missing/non-finite features must not pass the ML gate

        if self.is_trained:
            probas = self._proba(features)
            if probas is None:
                return 0.0  # corrupt inference fails closed, no heuristic rescue
            classes = list(self._model.classes_)

            if -1 not in classes:
                # Backward compatibility with legacy binary models
                p_up = float(probas[classes.index(1)]) if 1 in classes else 0.0
                p_up = self._calibrate(p_up, 2)
                if action == SignalAction.ENTER_LONG:
                    return p_up
                elif action == SignalAction.ENTER_SHORT:
                    return 1.0 - p_up
                return 0.0

            # 3-class logic (both branches fixed the same inversion):
            # master normalizes p_success across ALL outcomes
            # (p_success+p_chop+p_opposite); fix branch then calibrates
            # (shrinks toward uniform). The old p_success/(p_success+p_chop)
            # excluded the opposite class, so p_short=0.80/p_chop=0.05
            # scored a long at 0.75 instead of ~0.15.
            total_prob = float(np.sum(probas))
            if not math.isfinite(total_prob) or total_prob <= 0.0:
                return 0.0
            if action == SignalAction.ENTER_LONG:
                raw = float(probas[classes.index(1)]) if 1 in classes else 0.0
            elif action == SignalAction.ENTER_SHORT:
                raw = float(probas[classes.index(-1)]) if -1 in classes else 0.0
            else:
                return 0.0
            return self._calibrate(raw / total_prob, len(classes))

        return self._heuristic_score(features, action)

    def _heuristic_score(self, features: pd.Series, action: SignalAction) -> float:
        if action not in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            return 0.0
        p = self._heuristic_p_up(features)
        if action == SignalAction.ENTER_SHORT:
            # We assume a completely flat market gives p=0.5.
            # A strong downtrend gives low p, so (1.0 - p) is high.
            return 1.0 - p
        return p

    # ---- training ----

    def rollback(self) -> bool:
        """Restore previous model+meta retained by the promotion gate.

        Both ``.prev`` files must exist: restoring only one would pair a
        model with another model's metadata. Copies are atomic
        (write-temp-rename) and the backup is kept.
        """
        from app.ai.retrain import atomic_copy

        with self.train_lock:
            pairs = [(self.models_dir / (_f + ".prev"), self.models_dir / _f)
                     for _f in (MODEL_FILE, META_FILE)]
            if not all(src.exists() for src, _ in pairs):
                return False
            for src, dst in pairs:
                atomic_copy(src, dst)
            self._model = None
            self.meta = {}
            self._load()
            return self.is_trained
    def train(
        self,
        frames: dict[str, pd.DataFrame],
        horizon_bars: int = 15,
        threshold_pct: float = 0.10,
    ) -> dict:
        """Train under the shared train lock (see :attr:`train_lock`)."""
        with self.train_lock:
            return self._train_locked(frames, horizon_bars, threshold_pct)

    def _train_locked(
        self,
        frames: dict[str, pd.DataFrame],
        horizon_bars: int = 15,
        threshold_pct: float = 0.10,
    ) -> dict:
        """Train on {symbol: bar frame}; chronological 70/30 holdout validation."""
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.metrics import accuracy_score

        # Master (2026-12-09): track when each label becomes knowable.
        # The chronological split alone let final training labels use
        # validation-period bars. Label end = bar t+horizon (conservative
        # upper bound for the fix branch's first-hit/session-limited label).
        # Computed positionally so duplicate timestamps cannot expand rows.
        xs, ys, label_ends, included_symbols = [], [], [], []
        for symbol, df in frames.items():
            bars = df.sort_index()
            X, y = build_training_set(bars, horizon_bars, threshold_pct)
            if len(X) > 100:
                included_symbols.append(symbol)
                xs.append(X)
                ys.append(y)
                pos = bars.index.get_indexer(X.index)
                end_pos = pos + horizon_bars
                ends = pd.Series(
                    [bars.index[i] if 0 <= i < len(bars) else pd.NaT for i in end_pos],
                    index=X.index,
                )
                label_ends.append(ends)
                applog.info("ai.model", f"{symbol}: {len(X)} training samples")
        if not xs:
            raise ValueError("Not enough data to train (need >100 samples per symbol)")

        X = pd.concat(xs)
        y = pd.concat(ys)
        order = X.index.argsort()  # chronological across symbols
        X, y = X.iloc[order], y.iloc[order]

        split = int(len(X) * 0.7)
        if split < 200 or len(X) - split < 100:
            raise ValueError(f"Dataset too small to validate ({len(X)} samples)")
        # Purge (master exact label-end version, replacing the fix
        # branch's approximate bar-duration cutoff): drop training rows
        # whose label window reaches the validation start; fail rather
        # than silently train on leaked labels if too few remain.
        X_val, y_val = X.iloc[split:], y.iloc[split:]
        chronological_label_ends = pd.concat(label_ends).iloc[order]
        pre_validation = chronological_label_ends.iloc[:split]
        train_mask = (pre_validation < X_val.index[0]).to_numpy()
        X_train, y_train = X.iloc[:split].iloc[train_mask], y.iloc[:split].iloc[train_mask]
        if len(X_train) < 200:
            raise ValueError(
                f"Dataset too small after excluding overlapping labels ({len(X_train)} training samples)")
        if y_train.nunique() < 2:
            raise ValueError("Training labels are single-class; model would be degenerate")

        model = HistGradientBoostingClassifier(
            max_iter=300,
            learning_rate=0.06,
            max_depth=6,
            l2_regularization=1.0,
            # No early stopping: sklearn carves a random shuffled
            # validation split from the training slice, leaking future
            # bars into the stopping decision (temporal split broken).
            early_stopping=False,
            random_state=42,
        )
        model.fit(X_train.to_numpy(), y_train.to_numpy())

        proba = model.predict_proba(X_val.to_numpy())

        preds = model.predict(X_val.to_numpy())
        acc = float(accuracy_score(y_val, preds))

        # Promotion gate (manual train included), BOTH favourable
        # classes: P(+1) and P(-1) must each clear the OOS AUC floor,
        # beat the base-rate Brier (first-promotion gate), and stay
        # calibrated. The old gate checked only P(+1) (plus an averaged
        # OvR AUC), so a model useless at spotting downside -- the short
        # gate -- could still be promoted. Below gate: refuse, keep
        # incumbent untouched.
        from app.ai.retrain import evaluate_class_probabilities

        _classes = [int(c) for c in model.classes_]
        _y_list = [int(v) for v in y_val]

        def _metrics_for(cls: int):
            if cls not in _classes or len({1 if v == cls else 0 for v in _y_list}) < 2:
                return None
            return evaluate_class_probabilities(
                _y_list, proba[:, _classes.index(cls)], cls)

        _m_pos = _metrics_for(1)
        _m_neg = _metrics_for(-1)
        _brier_val = _m_pos.brier if _m_pos else 1.0
        # =============================================================================
        # [MODIFIED 2026-12-19]: Conditional Directional AUC Gate (+1 vs -1 Only)
        # ORIGINAL INTENT: Dual-class gate checked OvR AUC >= 0.55 for +1 and -1 separately.
        # REASON FOR CHANGE: Dec 19 walk-forward audit on 202k held-out Nov 15-Dec 18 bars
        # proved 3-class OvR AUC reached 0.60-0.67 purely via volatility (VOL_AUC=0.83-0.87)
        # while true directional AUC (+1 vs -1) was 0.504-0.515 (coin flip). Require genuine
        # directional separation (dir_auc >= 0.55) before promoting any model.
        # SAFE ROLLBACK: Remove the _dir_auc check inside _gate_failures below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # _gate_failures = []
        # for _label, _m in (("+1", _m_pos), ("-1", _m_neg)):
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        from app.ai.retrain import auc_score as _auc_score

        _dir_auc: float | None = None
        _vol_auc: float | None = None
        if 1 in _classes and -1 in _classes:
            _y_arr = np.asarray(_y_list, dtype=int)
            _p_pos = proba[:, _classes.index(1)]
            _p_neg = proba[:, _classes.index(-1)]
            _mask_dir = (_y_arr == 1) | (_y_arr == -1)
            if len(set(_y_arr[_mask_dir].tolist())) == 2:
                _y_dir = (_y_arr[_mask_dir] == 1).astype(int)
                _p_dir = _p_pos[_mask_dir] / np.maximum(_p_pos[_mask_dir] + _p_neg[_mask_dir], 1e-9)
                _dir_auc = round(_auc_score(_y_dir.tolist(), _p_dir.tolist()), 4)
            if len(set(_mask_dir.astype(int).tolist())) == 2:
                _vol_auc = round(_auc_score(_mask_dir.astype(int).tolist(), (_p_pos + _p_neg).tolist()), 4)

        _gate_failures = []
        if _dir_auc is not None and _dir_auc < 0.55:
            _gate_failures.append(f"Directional AUC (+1 vs -1) {_dir_auc:.3f} < 0.55 (vol_auc={_vol_auc})")
        for _label, _m in (("+1", _m_pos), ("-1", _m_neg)):
        # =============================================================================
            if _m is None:
                _gate_failures.append(f"{_label} class absent from model/validation")
                continue
            _base_brier = _m.base_rate * (1.0 - _m.base_rate)
            if _m.auc < 0.55:
                _gate_failures.append(f"AUC {_label} {_m.auc:.3f} < 0.55")
            if _m.brier > _base_brier + 0.01:
                _gate_failures.append(
                    f"Brier {_label} {_m.brier:.3f} > base {_base_brier:.3f} + 0.01")
            if _m.calibration_error > 0.15:
                _gate_failures.append(
                    f"ECE {_label} {_m.calibration_error:.3f} > 0.15")
        if _gate_failures:
            applog.warning(
                "ai.model",
                "Manual train promotion REFUSED: " + "; ".join(_gate_failures)
                + "; incumbent kept")
            return {**self.info(), "promoted": False,
                    "promotion_refused": "; ".join(_gate_failures),
                    "validation_auc": _m_pos.auc if _m_pos else None,
                    "validation_auc_negative": _m_neg.auc if _m_neg else None,
                    "validation_directional_auc": _dir_auc,
                    "validation_volatility_auc": _vol_auc,
                    "validation_brier": round(_brier_val, 4),
                    "samples": int(len(X))}
        # Retain incumbent for one-step rollback, then persist atomically
        # (write-temp-rename): a crash mid-dump must not leave a torn
        # model file paired with fresh meta.
        from app.ai.retrain import _dump_model_atomic, atomic_copy, atomic_write_bytes

        for _f in (MODEL_FILE, META_FILE):
            _src = self.models_dir / _f
            if _src.exists():
                atomic_copy(_src, self.models_dir / (_f + ".prev"))
        _dump_model_atomic(model, self.models_dir / MODEL_FILE)
        self.meta = {
            "trained_at": datetime.now(UTC).isoformat(),
            "samples": int(len(X)),
            "training_samples": len(X_train),
            "validation_samples": len(X_val),
            "purged_training_samples": split - len(X_train),
            "training_feature_start": X_train.index[0].isoformat(),
            "training_feature_end": X_train.index[-1].isoformat(),
            "training_label_end": pre_validation.iloc[train_mask].max().isoformat(),
            "validation_feature_start": X_val.index[0].isoformat(),
            "validation_label_end": chronological_label_ends.iloc[split:].max().isoformat(),
            "validation_auc": _m_pos.auc if _m_pos else None,
            "validation_auc_negative": _m_neg.auc if _m_neg else None,
            "validation_directional_auc": _dir_auc,
            "validation_volatility_auc": _vol_auc,
            "validation_brier": _m_pos.brier if _m_pos else None,
            "validation_brier_negative": _m_neg.brier if _m_neg else None,
            "validation_calibration_error": _m_pos.calibration_error if _m_pos else None,
            "validation_calibration_error_negative": (
                _m_neg.calibration_error if _m_neg else None),
            "validation_accuracy": round(acc, 4),
            # y is 3-class (-1/0/1): y.mean() was meaningless (a balanced
            # long/short dataset reported base_rate ~0). Report per-class.
            "base_rate": round(float((y == 1).mean()), 4),
            "class_rates": {
                str(cls): round(float((y == cls).mean()), 4) for cls in (-1, 0, 1)
            },
            "horizon_bars": horizon_bars,
            "threshold_pct": threshold_pct,
            "symbols": sorted(included_symbols),
            "features": FEATURE_COLUMNS,
        }
        atomic_write_bytes(self.models_dir / META_FILE,
                           json.dumps(self.meta, indent=2).encode())
        self._model = model
        applog.info(
            "ai.model",
            f"Model trained: {len(X)} samples, AUC {self.meta['validation_auc']}, "
            f"acc {acc:.3f} (base rate {self.meta['base_rate']:.3f})",
        )
        return {**self.info(), "promoted": True, "validation_brier": round(_brier_val, 4)}
