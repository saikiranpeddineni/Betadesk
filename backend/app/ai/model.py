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

    def _proba(self, features: pd.Series) -> np.ndarray | None:
        """Model probabilities with a hard feature-contract check."""
        x = features[FEATURE_COLUMNS].to_numpy(dtype=float).reshape(1, -1)
        try:
            return self._model.predict_proba(x)[0]
        except Exception as exc:  # noqa: BLE001
            applog.error("ai.model", f"Inference failed -- falling back to heuristic: {exc}")
            self._model = None
            return None

    # ---- inference ----

    @staticmethod
    def _heuristic_p_up(f: pd.Series) -> float:
        """Momentum-flavored logistic score used before any model is trained."""
        import math
        def _sigmoid(x: float) -> float:
            return 1.0 / (1.0 + math.exp(-x))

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

        return _sigmoid(z)
    def p_up(self, features: pd.Series) -> float:
        """Probability of a favorable upward move for the latest bar."""
        if self.is_trained:
            probas = self._proba(features)
            if probas is not None:
                classes = list(self._model.classes_)
                if 1 in classes:
                    return float(probas[classes.index(1)])
                return 0.0
        return self._heuristic_p_up(features)

    def score_action(self, features: pd.Series | None, action: SignalAction) -> float:
        """Probability the move is favorable for the proposed action."""
        if features is None or features[FEATURE_COLUMNS].isna().any():
            return 0.5  # warmup: neutral, neither boosts nor blocks

        if self.is_trained:
            probas = self._proba(features)
            if probas is None:
                return self._heuristic_score(features, action)
            classes = list(self._model.classes_)

            if -1 not in classes:
                # Backward compatibility with legacy binary models
                p_up = float(probas[classes.index(1)]) if 1 in classes else 0.0
                if action == SignalAction.ENTER_LONG:
                    return p_up
                elif action == SignalAction.ENTER_SHORT:
                    return 1.0 - p_up
                return 0.0

            # =============================================================================
            # [MODIFIED 2026-11-11]: Fix 3-Class Scoring Inversion & Normalize Across All Outcomes
            # ORIGINAL INTENT: 3-class probability normalization calculated p_success / (p_success + p_fail)
            # using only class 1 and class 0 for longs, omitting class -1 (severe downside move).
            # REASON FOR CHANGE: When downside breakdown probability p(-1) spiked (e.g. 0.80) and chop p(0)
            # collapsed (0.05), a tiny upside probability p(1)=0.15 produced an inflated score 0.15/0.20=75%,
            # paradoxically triggering high-confidence long buys directly into market dumps.
            # Normalizing across all outcomes (p_success + p_fail + p_opposite = 1.0) guarantees that high
            # adverse directional probabilities penalize rather than inflate the action score.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # # New 3-class model logic
            # if action == SignalAction.ENTER_LONG:
            #     p_success = float(probas[classes.index(1)]) if 1 in classes else 0.0
            #     p_fail = float(probas[classes.index(0)]) if 0 in classes else 1.0
            #     return p_success / (p_success + p_fail) if (p_success + p_fail) > 0 else 0.0
            # elif action == SignalAction.ENTER_SHORT:
            #     p_success = float(probas[classes.index(-1)]) if -1 in classes else 0.0
            #     p_fail = float(probas[classes.index(0)]) if 0 in classes else 1.0
            #     return p_success / (p_success + p_fail) if (p_success + p_fail) > 0 else 0.0
            # return 0.0
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            total_prob = sum(float(probas[i]) for i in range(len(classes)))
            if total_prob <= 0.0:
                return 0.0
            if action == SignalAction.ENTER_LONG:
                p_success = float(probas[classes.index(1)]) if 1 in classes else 0.0
                return p_success / total_prob
            elif action == SignalAction.ENTER_SHORT:
                p_success = float(probas[classes.index(-1)]) if -1 in classes else 0.0
                return p_success / total_prob
            return 0.0
            # =============================================================================

        return self._heuristic_score(features, action)

    def _heuristic_score(self, features: pd.Series, action: SignalAction) -> float:
        p = self._heuristic_p_up(features)
        if action == SignalAction.ENTER_SHORT:
            # We assume a completely flat market gives p=0.5.
            # A strong downtrend gives low p, so (1.0 - p) is high.
            return 1.0 - p
        return p

    # ---- training ----

    def train(
        self,
        frames: dict[str, pd.DataFrame],
        horizon_bars: int = 15,
        threshold_pct: float = 0.10,
    ) -> dict:
        """Train on {symbol: bar frame}; chronological 70/30 holdout validation."""
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.metrics import accuracy_score, roc_auc_score

        # [MODIFIED 2026-12-09]: Track when each label becomes knowable.
        # The previous chronological split used feature timestamps alone,
        # allowing the final training labels to use validation-period bars.
        # xs, ys = [], []
        # for symbol, df in frames.items():
        #     X, y = build_training_set(df, horizon_bars, threshold_pct)
        #     if len(X) > 100:
        #         xs.append(X)
        #         ys.append(y)
        xs, ys, label_ends = [], [], []
        for symbol, df in frames.items():
            bars = df.sort_index()
            X, y = build_training_set(bars, horizon_bars, threshold_pct)
            if len(X) > 100:
                xs.append(X)
                ys.append(y)
                label_end = pd.Series(bars.index, index=bars.index).shift(-horizon_bars)
                label_ends.append(label_end.loc[X.index])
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
        # X_train, X_val = X.iloc[:split], X.iloc[split:]
        # y_train, y_val = y.iloc[:split], y.iloc[split:]
        X_val, y_val = X.iloc[split:], y.iloc[split:]
        chronological_label_ends = pd.concat(label_ends).iloc[order]
        pre_validation = chronological_label_ends.iloc[:split]
        train_mask = (pre_validation < X_val.index[0]).to_numpy()
        X_train, y_train = X.iloc[:split].iloc[train_mask], y.iloc[:split].iloc[train_mask]
        if len(X_train) < 200:
            raise ValueError(f"Dataset too small after excluding overlapping labels ({len(X_train)} training samples)")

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
        except Exception:
            auc = float("nan")

        preds = model.predict(X_val.to_numpy())
        acc = float(accuracy_score(y_val, preds))

        import joblib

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
            "base_rate": round(float(y.mean()), 4),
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
        return self.info()
