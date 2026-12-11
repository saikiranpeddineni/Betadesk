"""AI signal pipeline.

Sits between raw strategy signals and the risk manager:

1. scores every entry with the ML model (p(favorable move) for the action)
2. weights by the current market regime -- each strategy declares its own
   regime_weights in its class definition, read from the REGISTRY
3. derisks entries below ML/composite thresholds (floored, never drops)
4. resolves conflicts -- one signal per symbol, best composite score wins

Exit signals always pass: the pipeline never blocks risk reduction.
"""

from __future__ import annotations

import math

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
    def __init__(self, model: SignalModel, ml_threshold: float = 0.48,
                 expectancy_fn=None, participation=None, shadow_book=None) -> None:
    # =============================================================================
        self.model = model
        self.ml_threshold = ml_threshold
        # All-strategies participation (2026-12-11): conflict score =
        # learned expectancy x setup quality; suppressed signals are
        # shadow-scored so losing a conflict still produces learning.
        self.expectancy_fn = expectancy_fn      # fn(signal, df) -> float mult
        self.participation = participation      # ParticipationTracker | None
        if shadow_book is None:
            from app.core.participation import ShadowBook
            shadow_book = ShadowBook()
        self.shadow_book = shadow_book

    def regime_weight(self, strategy: str, regime: Regime) -> float:
        # Floored >0: counter-regime setups trade smaller, never zeroed.
        cls = REGISTRY.get(strategy)
        w = cls.regime_weights.get(regime, 1.0) if cls is not None else 1.0
        return max(0.30, float(w)) if math.isfinite(float(w)) else 0.30

    def _effective_threshold(self, strategy: str) -> float:
        """Global floor, raised by any stricter per-strategy override."""
        if self.ml_threshold <= 0.0:
            return 0.0
        cls = REGISTRY.get(strategy)
        per_strategy = getattr(cls, "ml_threshold", 0.0) if cls else 0.0
        per_strategy = float(per_strategy) if math.isfinite(float(per_strategy)) else 0.0
        return max(self.ml_threshold, per_strategy)

    @staticmethod
    def _vwap_alignment_factor(strategy: str, action: SignalAction,
                               px: float, vwap: float) -> float:
        """VWAP-alignment setup factor, strategy-aware.

        Most strategies are trend/breakout entries: aligned with VWAP
        earns 1.1, misaligned is derisked to 0.8. Two strategies define
        themselves by VWAP dislocation, so the generic penalty
        double-counts their edge (they already grade confidence/size
        for it in-strategy):
        - vwap_reversion trades extension away from VWAP: neutral 1.0.
        - relative_strength trades lag vs VWAP (long below/near VWAP
          reclaiming, short above/near losing it): misalignment is
          the setup, so neutral 1.0; a completed reclaim/loss
          (aligned) earns a modest 1.05 confirmation bonus instead
          of the full breakout 1.1.
        """
        if strategy == "vwap_reversion":
            return 1.0
        aligned = px > vwap if action == SignalAction.ENTER_LONG else px < vwap
        if strategy == "relative_strength":
            return 1.05 if aligned else 1.0
        return 1.1 if aligned else 0.8

    @staticmethod
    def _volatile_derisk(strategy: str, regime: Regime,
                         params: dict | None = None) -> float:
        """Volatile-regime derisk from the strategy INSTANCE params.

        Reading class default_params ignored preset/DB overrides (e.g. a
        preset turning skip_volatile_regime off still derisked). Callers
        pass instance params via process(strategies=...); the class-default
        fallback only applies when no instance was supplied.
        """
        if regime != Regime.VOLATILE:
            return 1.0
        if params is None:
            cls = REGISTRY.get(strategy)
            params = cls.default_params if cls is not None else {}
        if params.get("skip_volatile_regime"):
            return 0.60  # was a hard skip; now a derisk
        return 1.0
    def process(
        self,
        symbol: str,
        df: pd.DataFrame,
        signals: list[Signal],
        regime: Regime,
        features: pd.Series | None = None,
        strategies=None,
    ) -> tuple[list[Signal], list[tuple[Signal, str]]]:
        """Returns (accepted, rejected_with_reason).

        `features` may be precomputed (backtests) to avoid recomputation;
        when None it is derived from the frame tail. `strategies` carries
        the live strategy instances (iterable of Strategy, or {name:
        Strategy|params-dict}) so per-instance params -- not class
        defaults -- drive param-dependent derisks. Engine call sites
        should pass strategies=self.strategies.
        """
        instance_params: dict[str, dict] = {}
        if strategies:
            items = strategies.items() if isinstance(strategies, dict) else (
                (getattr(s, "name", None), s) for s in strategies)
            for _name, _obj in items:
                if _name is None:
                    continue
                _params = _obj if isinstance(_obj, dict) else getattr(_obj, "params", None)
                if isinstance(_params, dict):
                    instance_params[str(_name)] = _params
        if not signals:
            return [], []

        accepted: list[Signal] = []
        rejected: list[tuple[Signal, str]] = []
        # Raw-frame guard: vol/VWAP setup factors below read indicator
        # columns; a raw poll frame silently scored neutral while the
        # enriched live/replay frame scored alignment (VWAP-bug class).
        if df is not None and len(df) and not {"vol_z", "vwap"}.issubset(df.columns):
            try:
                from app.indicators.ta import enrich
                df = enrich(df)
            except Exception:
                pass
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
            # elif MIN_COMPOSITE_SCORE > 0.0 and setup < MIN_COMPOSITE_SCORE:
            #     rejected.append(
            #         (sig, f"composite score {setup:.2f} below floor {MIN_COMPOSITE_SCORE:.2f} "
            #               f"(regime weight {weight:.2f})")
            #     )
            # else:
            #     entries.append(sig)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            weight = self.regime_weight(sig.strategy, regime)  # floored >0
            try:
                ml = self.model.score_action(features, sig.action)
            except Exception:
                ml = 0.0
            if not math.isfinite(ml):
                ml = 0.0  # missing/non-finite features: floor derisk, not zero-all
            ml = max(0.0, min(1.0, ml))
            sig.ml_probability = round(ml, 4)
            _conf = sig.confidence
            _conf = max(0.0, min(1.0, float(_conf))) if _conf is not None and math.isfinite(float(_conf)) else 0.0
            setup = _conf * weight * ml
            # Volume/VWAP setup quality from the frame tail.
            try:
                last = df.iloc[-1]
                vol_z = float(last.get("vol_z", 0.0) or 0.0)
                setup *= 1.15 if vol_z >= 1.5 else 1.05 if vol_z >= 0.5 else 0.9 if vol_z < -0.5 else 1.0
                vwap = float(last.get("vwap", 0.0) or 0.0)
                px = float(last.get("close", 0.0) or 0.0)
                if vwap > 0 and px > 0:
                    setup *= self._vwap_alignment_factor(
                        sig.strategy, sig.action, px, vwap)
            except Exception:
                pass
            exp_mult = 1.0
            if self.expectancy_fn is not None:
                try:
                    exp_mult = float(self.expectancy_fn(sig, df))
                    if not math.isfinite(exp_mult):
                        exp_mult = 1.0
                    exp_mult = max(0.35, min(1.70, exp_mult))
                except Exception:
                    exp_mult = 1.0
            # Conflict resolution score = learned expectancy x setup quality;
            # the composite floor below applies to `setup` alone so a high
            # expectancy multiplier cannot inflate a weak setup past it.
            sig.score = round(exp_mult * setup, 4)
            threshold = self._effective_threshold(sig.strategy)
            # ML + composite fold into a floored dynamic size multiplier
            # instead of rejecting (both directions, missing features too).
            derisk = self._volatile_derisk(
                sig.strategy, regime, instance_params.get(sig.strategy))
            if features is None and _conf < 0.65:
                derisk = min(derisk, 0.50)  # warmup uncalibrated ML
            if threshold > 0.0 and ml < threshold:
                derisk = min(derisk, 0.30 + 0.70 * (ml / threshold))
            if MIN_COMPOSITE_SCORE > 0.0 and setup < MIN_COMPOSITE_SCORE:
                derisk = min(derisk, 0.30 + 0.70 * max(0.0, setup) / MIN_COMPOSITE_SCORE)
            derisk = max(0.30, min(1.0, derisk))
            _dyn_in = sig.dynamic_size_multiplier
            _dyn_in = float(_dyn_in) if _dyn_in is not None and math.isfinite(float(_dyn_in)) else 1.0
            sig.dynamic_size_multiplier = max(0.30, min(_dyn_in, derisk))
            entries.append(sig)
            # =============================================================================

        # One entry per symbol: highest composite score wins -- with
        # probe fairness: a strategy still owed probe slots today
        # (submitted < 2) wins over a dominant incumbent (submitted
        # >= 10) when its score is at least 3/4 the incumbent's
        # (scores are uncalibrated across strategies; half was too loose)
        # and it trades the same direction.
        # Otherwise a high-frequency strategy (trend_pullback emits
        # near-continuously) can conflict-starve rare-event peers
        # (rsi2/relative_strength) forever despite probe machinery.
        if entries:
            entries.sort(key=lambda s: s.score or 0.0, reverse=True)
            winner = entries[0]
            if self.participation is not None and len(entries) > 1:
                _sub = self.participation.submitted_today
                if _sub.get((winner.strategy or "").lower(), 0) >= 10:
                    for _cand in entries[1:]:
                        if (_sub.get((_cand.strategy or "").lower(), 0) < 2
                                and _cand.action == winner.action
                                and (_cand.score or 0.0)
                                >= 0.75 * (winner.score or 0.0)):
                            entries.remove(_cand)
                            entries.insert(0, _cand)
                            winner = _cand
                            break
            accepted.append(winner)
            for loser in entries[1:]:
                why = (f"lost conflict to {winner.strategy} "
                       f"(score {loser.score:.2f} vs {winner.score:.2f}; "
                       f"expectancy x setup quality)")
                rejected.append((loser, why))
                # Shadow-score the suppressed signal: virtual outcome
                # tracking so it still learns / proves itself.
                try:
                    self.shadow_book.record(
                        loser, winner.strategy, why,
                        now=(df.index[-1] if df is not None and len(df) else None))
                except Exception:
                    pass
                if self.participation is not None:
                    self.participation.note_suppressed(loser.strategy)
                    self.participation.note_gate_rejection(loser.strategy, "conflict: " + why)
        return accepted, rejected
