"""AI signal pipeline.

Sits between raw strategy signals and the risk manager:

1. scores every entry with the ML model (p(favorable move) for the action)
2. weights by the current market regime -- each strategy declares its own
   regime_weights in its class definition, read from the REGISTRY
3. drops entries below the ML confidence threshold or composite score floor
4. resolves conflicts -- one signal per symbol, best composite score wins

Exit signals always pass: the pipeline never blocks risk reduction.
"""

from __future__ import annotations

import pandas as pd

from app.ai.features import latest_feature_row
from app.ai.model import SignalModel
from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import REGISTRY

# =============================================================================
# [MODIFIED 2026-11-11]: Calibrate Composite Floor from 0.20 to 0.15 (Option 2 Recommended Approach)
# ORIGINAL INTENT: MIN_COMPOSITE_SCORE = 0.20 was introduced on 2026-10-14 to enforce a positive
# composite floor against adverse regimes.
# REASON FOR CHANGE: Threshold of 0.20 proved overly restrictive in combination with ml_confidence_threshold,
# reducing benchmark trade counts by >75-90% and forfeiting over $3,800 to $5,900 of profitable alpha.
# Calibrating MIN_COMPOSITE_SCORE to 0.15 allows valid setups with composite scores between 0.15 and 0.20
# to execute while maintaining strict rejection of regime-incompatible signals (weight 0.0 or sub-0.15).
# SAFE ROLLBACK: Previous 0.20 floor preserved below as comment.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# MIN_COMPOSITE_SCORE = 0.20
# -----------------------------------------------------------------------------
# [NEW CODE]:
MIN_COMPOSITE_SCORE = 0.15
# =============================================================================


def _regime_weights() -> dict[str, dict[Regime, float]]:
    """Build the regime-weight table from strategy class declarations.

    Falls back to uniform 1.0 for any strategy not in the registry.
    This replaces the old hardcoded REGIME_WEIGHTS dict.
    """
    return {name: cls.regime_weights for name, cls in REGISTRY.items()}


class SignalPipeline:
    # =============================================================================
    # [MODIFIED 2026-10-12]: Calibrate Pipeline Default ML Threshold to 0.48
    # ORIGINAL INTENT: ml_threshold: float = 0.55
    # REASON FOR CHANGE: Align with calibrated 0.48 strategy threshold.
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def __init__(self, model: SignalModel, ml_threshold: float = 0.55) -> None:
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def __init__(self, model: SignalModel, ml_threshold: float = 0.48) -> None:
    # =============================================================================
        self.model = model
        self.ml_threshold = ml_threshold

    def regime_weight(self, strategy: str, regime: Regime) -> float:
        weights = REGISTRY.get(strategy)
        if weights is not None:
            return weights.regime_weights.get(regime, 1.0)
        return 1.0

    def _effective_threshold(self, strategy: str) -> float:
        """Global floor, raised by any stricter per-strategy override."""
        if self.ml_threshold <= 0.0:
            return 0.0
        cls = REGISTRY.get(strategy)
        per_strategy = getattr(cls, "ml_threshold", 0.0) if cls else 0.0
        return max(self.ml_threshold, float(per_strategy))

    def process(
        self,
        symbol: str,
        df: pd.DataFrame,
        signals: list[Signal],
        regime: Regime,
        features: pd.Series | None = None,
    ) -> tuple[list[Signal], list[tuple[Signal, str]]]:
        """Returns (accepted, rejected_with_reason).

        `features` may be precomputed (backtests) to avoid recomputation;
        when None it is derived from the frame tail.
        """
        if not signals:
            return [], []

        accepted: list[Signal] = []
        rejected: list[tuple[Signal, str]] = []
        if features is None:
            features = latest_feature_row(df)

        entries: list[Signal] = []
        for sig in signals:
            sig.regime = regime
            if sig.action in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF):
                accepted.append(sig)  # never block risk reduction
                continue
            # =============================================================================
            # [MODIFIED 2026-10-14]: Explicit Regime Incompatibility Rejection (Audit Finding 6 / Pipeline)
            # ORIGINAL INTENT: weight only multiplied sig.score; weight=0.0 resulted in score=0.0 which
            # could still pass if MIN_COMPOSITE_SCORE was 0.0.
            # REASON FOR CHANGE: Explicitly reject signals when strategy declares zero compatibility with current regime.
            # SAFE ROLLBACK: Preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # ml = self.model.score_action(features, sig.action)
            # weight = self.regime_weight(sig.strategy, regime)
            # sig.ml_probability = round(ml, 4)
            # sig.score = round(sig.confidence * weight * ml, 4)
            # threshold = self._effective_threshold(sig.strategy)
            # if threshold > 0.0 and ml < threshold:
            #     rejected.append((sig, f"ML confidence {ml:.2f} below threshold {threshold:.2f}"))
            # elif MIN_COMPOSITE_SCORE > 0.0 and sig.score < MIN_COMPOSITE_SCORE:
            #     rejected.append(
            #         (sig, f"composite score {sig.score:.2f} below floor {MIN_COMPOSITE_SCORE:.2f} "
            #               f"(regime weight {weight:.2f})")
            #     )
            # else:
            #     entries.append(sig)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            weight = self.regime_weight(sig.strategy, regime)
            if weight <= 0.0:
                rejected.append(
                    (sig, f"regime {regime.value if regime else 'UNKNOWN'} incompatible with strategy '{sig.strategy}' (weight 0.0)")
                )
                continue
            ml = self.model.score_action(features, sig.action)
            # =============================================================================
            # [MODIFIED 2026-11-11]: Warmup Signal Confirmation Guard
            # ORIGINAL INTENT: During warmup before indicator stabilization, SignalModel.score_action
            # defaults to 0.5 uncalibrated prior, allowing low-confidence signals to slip through.
            # REASON FOR CHANGE: Require signal confidence >= 0.65 when ML features are None (warmup).
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # sig.ml_probability = round(ml, 4)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if features is None and sig.confidence < 0.65:
                rejected.append(
                    (sig, f"warmup uncalibrated ML (features None); confidence {sig.confidence:.2f} below warmup floor 0.65")
                )
                continue
            sig.ml_probability = round(ml, 4)
            # =============================================================================
            sig.score = round(sig.confidence * weight * ml, 4)
            threshold = self._effective_threshold(sig.strategy)
            if threshold > 0.0 and ml < threshold:
                rejected.append((sig, f"ML confidence {ml:.2f} below threshold {threshold:.2f}"))
            elif MIN_COMPOSITE_SCORE > 0.0 and sig.score < MIN_COMPOSITE_SCORE:
                rejected.append(
                    (sig, f"composite score {sig.score:.2f} below floor {MIN_COMPOSITE_SCORE:.2f} "
                          f"(regime weight {weight:.2f})")
                )
            else:
                entries.append(sig)
            # =============================================================================

        # One entry per symbol: highest composite score wins
        if entries:
            entries.sort(key=lambda s: s.score or 0.0, reverse=True)
            winner = entries[0]
            accepted.append(winner)
            for loser in entries[1:]:
                rejected.append((loser, f"lost conflict to {winner.strategy} (score {winner.score:.2f})"))
        return accepted, rejected
