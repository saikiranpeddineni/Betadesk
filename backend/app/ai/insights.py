"""AI insight generation.

Turns engine state (regimes, gated signals, risk posture, performance,
model status) into human-readable insight cards for the UI. Fully local.

The former optional Anthropic ``llm_narrative`` was removed: nothing
called it, so the configured Anthropic key was consumed nowhere while
looking wired. ``anthropic_api_key`` is still accepted (and ignored)
for call-site compatibility; the engine should stop passing it.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any

from app.ai.regime import REGIME_LABELS
from app.core.domain import InsightItem, Regime, Signal
from app.core.logging import applog

#: Severity for every verdict/urgency the council can emit. Exit
#: urgencies arrive through on_gemini_decision(verdict=urgency); the old
#: mapping treated everything non-APPROVED/DERISK as "error", so a HOLD
#: rendered as an error card.
_VERDICT_SEVERITY = {
    "APPROVED": "success",
    "EXTEND_RUNNER": "success",
    "HOLD": "info",
    "DERISK": "warning",
    "SCRATCH_EARLY": "warning",
    "TAKE_PROFIT_NOW": "warning",
    "EXIT_CONFIRMED": "warning",
    "REJECTED": "error",
}


def _finite(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


class InsightEngine:
    def __init__(self, anthropic_api_key: str = "", max_items: int = 60) -> None:
        # Accepted for compatibility, deliberately unused (see module
        # docstring). Logged once so a configured-but-dead key is visible
        # rather than silently implying a narrative feature exists.
        self.anthropic_api_key = ""
        if anthropic_api_key:
            applog.info(
                "ai.insights",
                "Anthropic API key configured but LLM narrative was removed; key ignored")
        self.items: deque[InsightItem] = deque(maxlen=max(1, int(max_items)))

    def recent(self, limit: int = 30) -> list[InsightItem]:
        # limit=0 must mean "none": list[-0:] is the whole list.
        if limit is None or int(limit) <= 0:
            return []
        return list(self.items)[-int(limit):]

    def _add(self, item: InsightItem) -> InsightItem:
        self.items.append(item)
        return item

    # ---- generators (called by the engine) ----

    def on_regime_change(self, symbol: str, regime: Regime, details: dict) -> InsightItem:
        pieces = []
        er = _finite(details.get("er"))
        if er is not None:
            pieces.append(f"efficiency {er:.2f}")
        vol_pct = _finite(details.get("vol_percentile"))
        if vol_pct is not None:
            pieces.append(f"vol percentile {vol_pct * 100:.0f}%")
        severity = "warning" if regime == Regime.VOLATILE else "info"
        return self._add(
            InsightItem(
                kind="regime",
                symbol=symbol,
                title=f"{symbol}: {REGIME_LABELS[regime]}",
                detail=f"Regime shifted to {REGIME_LABELS[regime]} ({', '.join(pieces) or 'warmup'}). "
                f"Strategy weights adjusted.",
                severity=severity,
            )
        )

    def on_signal(self, signal: Signal, gated: bool, gate_reason: str = "") -> InsightItem:
        ml_val = _finite(signal.ml_probability)
        ml = f"{ml_val * 100:.0f}%" if ml_val is not None else "n/a"
        action = signal.action.replace("_", " ")
        if gated:
            title = f"{signal.symbol}: {action} candidate rejected"
            detail = (
                f"{signal.strategy} proposed {action} ({signal.reason}) with ML confidence {ml}, "
                f"but was rejected: {gate_reason}."
            )
            severity = "info"
        else:
            title = f"{signal.symbol}: {action} signal accepted"
            detail = (
                f"{signal.strategy}: {signal.reason}. ML confidence {ml}, "
                f"composite score {signal.score:.2f}." if _finite(signal.score) is not None else
                f"{signal.strategy}: {signal.reason}. ML confidence {ml}."
            )
            severity = "success"
        return self._add(
            InsightItem(kind="signal", symbol=signal.symbol, title=title, detail=detail, severity=severity)
        )

    def on_risk_event(self, title: str, detail: str, severity: str = "warning") -> InsightItem:
        return self._add(InsightItem(kind="risk", title=title, detail=detail, severity=severity))

    def on_gemini_decision(self, symbol: str, verdict: str, reason: str, trap_risk: str = "LOW") -> InsightItem:
        verdict = str(verdict or "").upper().strip()
        sev = _VERDICT_SEVERITY.get(verdict, "warning")
        trap_risk = trap_risk if trap_risk in ("LOW", "MEDIUM", "HIGH") else "HIGH"
        return self._add(
            InsightItem(
                kind="ai_agent",
                symbol=symbol,
                title=f"Gemini AI Council: {symbol} {verdict}",
                detail=f"{reason} (Trap risk: {trap_risk})",
                severity=sev,
            )
        )

    def on_performance(self, stats: dict, day_pnl: float) -> InsightItem:
        pf = stats.get("profit_factor")
        total_trades = stats.get("total_trades", 0)
        win_rate = stats.get("win_rate", 0.0)
        detail = (
            f"Session P&L {day_pnl:+,.2f}. {total_trades} trades, "
            f"win rate {win_rate}%"
        )
        if pf is not None:
            detail += f", profit factor {pf}"
        detail += "."
        severity = "success" if day_pnl >= 0 else "warning"
        return self._add(InsightItem(kind="performance", title="Session performance", detail=detail, severity=severity))

    def on_model_status(self, info: dict) -> InsightItem:
        info = info if isinstance(info, dict) else {}
        # Accept SignalModel.info() (validation_auc), MLRetrainer meta
        # (oos.auc / validation_auc), and RetrainResult.to_dict()
        # (challenger.auc) shapes.
        auc = _finite(info.get("validation_auc"))
        if auc is None:
            for nest in ("oos", "challenger"):
                sub = info.get(nest)
                if isinstance(sub, dict):
                    auc = _finite(sub.get("auc"))
                    if auc is not None:
                        break
        auc_neg = _finite(info.get("validation_auc_negative"))
        if auc_neg is None:
            for nest in ("oos_negative", "challenger_negative"):
                sub = info.get(nest)
                if isinstance(sub, dict):
                    auc_neg = _finite(sub.get("auc"))
                    if auc_neg is not None:
                        break
        trained = bool(info.get("trained")) or auc is not None
        if trained:
            trained_at = str(info.get("trained_at") or info.get("last_trained_at") or "?")
            samples = info.get("samples")
            if samples is None and info.get("n_train") is not None:
                samples = int(info.get("n_train") or 0) + int(info.get("n_oos") or 0)
            auc_str = f"{auc:.3f}" if auc is not None else "n/a"
            if auc_neg is not None:
                auc_str += f" / downside {auc_neg:.3f}"
            title = "ML model active"
            detail = (
                f"Gradient boosting model trained {trained_at[:10]} on "
                f"{samples if samples is not None else '?'} samples "
                f"(validation AUC {auc_str})."
            )
            severity = "success"
        else:
            title = "Heuristic AI gate active"
            detail = (
                "No trained model found -- signals are gated by a transparent momentum heuristic. "
                "Train a model from the AI panel for a data-driven gate."
            )
            severity = "info"
        return self._add(InsightItem(kind="model", title=title, detail=detail, severity=severity))
