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
                expected = list(meta.get("features") or [])
                if expected and expected != FEATURE_COLUMNS:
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
                self._model = candidate
                self.meta = meta
                applog.info("ai.model", f"Loaded trained model ({self.meta.get('trained_at', '?')})")
            except Exception as exc:  # noqa: BLE001
                applog.error("ai.model", f"Failed to load model: {exc}")
                self._model = None
                self.meta = {}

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
            applog.error("ai.model", "Inference returned non-finite probabilities -- falling back to heuristic")
            self._model = None
            return None
        return np.clip(probas, 0.0, 1.0)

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
            if probas is not None:
                classes = list(self._model.classes_)
                if 1 in classes:
                    return self._calibrate(float(probas[classes.index(1)]), len(classes))
                return 0.0
        return self._heuristic_p_up(features)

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
        """Restore previous model retained by the promotion gate."""
        import shutil
        ok = False
        for _f in (MODEL_FILE, META_FILE):
            _prev = self.models_dir / (_f + ".prev")
            if _prev.exists():
                shutil.copyfile(_prev, self.models_dir / _f); ok = True
        if ok:
            self._model = None; self.meta = {}; self._load()
        return ok
    def train(
        self,
        frames: dict[str, pd.DataFrame],
        horizon_bars: int = 15,
        threshold_pct: float = 0.10,
    ) -> dict:
        """Train on {symbol: bar frame}; chronological 70/30 holdout validation."""
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.metrics import accuracy_score, roc_auc_score

        # Master (2026-12-09): track when each label becomes knowable.
        # The chronological split alone let final training labels use
        # validation-period bars. Label end = bar t+horizon (conservative
        # upper bound for the fix branch's first-hit/session-limited label).
        # Computed positionally so duplicate timestamps cannot expand rows.
        xs, ys, label_ends = [], [], []
        for symbol, df in frames.items():
            bars = df.sort_index()
            X, y = build_training_set(bars, horizon_bars, threshold_pct)
            if len(X) > 100:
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
            early_stopping=True,
            random_state=42,
        )
        model.fit(X_train.to_numpy(), y_train.to_numpy())

        proba = model.predict_proba(X_val.to_numpy())
        try:
            auc = float(roc_auc_score(y_val, proba, multi_class="ovr")) if y_val.nunique() > 1 else float("nan")
        except Exception as exc:  # noqa: BLE001
            applog.warning("ai.model", f"Validation AUC unavailable: {exc}")
            auc = float("nan")

        preds = model.predict(X_val.to_numpy())
        acc = float(accuracy_score(y_val, preds))

        import joblib
        # Promotion gate (manual train included): OOS AUC floor + Brier
        # no worse than base-rate. Below floor: refuse, keep incumbent.
        from app.ai.retrain import brier_score as _brier
        _classes = list(model.classes_)
        _p_pos = proba[:, _classes.index(1)] if 1 in _classes else proba[:, -1]
        _y_bin = [1 if int(v) == 1 else 0 for v in y_val]
        _base = float(np.mean(_y_bin)) if _y_bin else 0.0
        _brier_val = _brier(_y_bin, [float(x) for x in _p_pos])
        _brier_base = _brier(_y_bin, [_base] * len(_y_bin))
        if not (auc == auc and auc >= 0.55 and _brier_val <= _brier_base + 0.01):
            applog.warning("ai.model",
                           f"Manual train promotion REFUSED: AUC {auc:.3f} (floor 0.55), "
                           f"Brier {_brier_val:.3f} vs base {_brier_base:.3f}; incumbent kept")
            return {**self.info(), "promoted": False,
                    "promotion_refused": f"AUC {auc:.3f} / Brier {_brier_val:.3f} below gate",
                    "validation_auc": round(auc, 4) if auc == auc else None,
                    "validation_brier": round(_brier_val, 4),
                    "samples": int(len(X))}
        # Retain incumbent for one-step rollback.
        import shutil
        for _f in (MODEL_FILE, META_FILE):
            _src = self.models_dir / _f
            if _src.exists():
                shutil.copyfile(_src, self.models_dir / (_f + ".prev"))

        joblib.dump(model, self.models_dir / MODEL_FILE)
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
            "validation_auc": round(auc, 4) if not np.isnan(auc) else None,
            "validation_accuracy": round(acc, 4),
            # y is 3-class (-1/0/1): y.mean() was meaningless (a balanced
            # long/short dataset reported base_rate ~0). Report per-class.
            "base_rate": round(float((y == 1).mean()), 4),
            "class_rates": {
                str(cls): round(float((y == cls).mean()), 4) for cls in (-1, 0, 1)
            },
            "horizon_bars": horizon_bars,
            "threshold_pct": threshold_pct,
            "symbols": sorted(frames.keys()),
            "features": FEATURE_COLUMNS,
        }
        (self.models_dir / META_FILE).write_text(json.dumps(self.meta, indent=2))
        self._model = model
        applog.info(
            "ai.model",
            f"Model trained: {len(X)} samples, AUC {self.meta['validation_auc']}, "
            f"acc {acc:.3f} (base rate {self.meta['base_rate']:.3f})",
        )
        return {**self.info(), "promoted": True, "validation_brier": round(_brier_val, 4)}
