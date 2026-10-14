"""Market regime detection.

Classifies each symbol's current tape into trend-up / trend-down / range /
volatile using the Kaufman efficiency ratio, EMA slope and the ATR
percentile. The strategy pipeline reweights strategies by regime so the
system adapts as conditions change.
"""

from __future__ import annotations

import os

import pandas as pd

from app.core.domain import Regime

ER_TREND_THRESHOLD = 0.30
ER_TREND_ENTER = 0.32
ER_TREND_EXIT = 0.22
VOL_PERCENTILE_THRESHOLD = 0.85
SLOPE_LOOKBACK = 10
SLOPE_MIN_PCT = 0.02  # |10-bar EMA20 slope| below this counts as directionless


def detect_regime(df: pd.DataFrame, prev_regime: Regime | None = None) -> tuple[Regime, dict]:
    """Classify the latest bar of an enriched frame with dual-threshold hysteresis.

    Returns (regime, details).
    """
    details: dict = {"er": None, "slope_pct": None, "vol_percentile": None}
    if df.empty or len(df) < 60 or "er20" not in df.columns:
        return Regime.RANGE, details

    # =============================================================================
    # [MODIFIED 2026-10-14]: True Dual-Threshold Schmitt Trigger Hysteresis (P2-24)
    # ORIGINAL INTENT: 2-bar mean smoothing was used instead of true stateful hysteresis.
    # REASON FOR CHANGE: Enforce P2-24: true dual-threshold Schmitt trigger (enter >= 0.32, exit < 0.22)
    # prevents whipsawing across the boundary on single-bar indicator noise.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # er_series = df["er20"].iloc[-2:] if len(df) >= 2 else df["er20"].iloc[-1:]
    # er = er_series.mean() if not er_series.empty else df["er20"].iloc[-1]
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    er = df["er20"].iloc[-1]
    # =============================================================================
    atr_pct = (df["atr14"] / df["close"] * 100.0).tail(390).dropna()
    current_vol = atr_pct.iloc[-1] if len(atr_pct) else float("nan")
    vol_percentile = (
        float((atr_pct <= current_vol).mean()) if pd.notna(current_vol) and len(atr_pct) else 0.5
    )

    ema = df["ema20"]
    slope_pct = 0.0
    if len(ema) > SLOPE_LOOKBACK and pd.notna(ema.iloc[-1]) and pd.notna(ema.iloc[-1 - SLOPE_LOOKBACK]):
        slope_pct = float((ema.iloc[-1] / ema.iloc[-1 - SLOPE_LOOKBACK] - 1.0) * 100.0)

    er_val = float(er) if pd.notna(er) else 0.0
    details = {
        "er": round(er_val, 3),
        "slope_pct": round(slope_pct, 4),
        "vol_percentile": round(vol_percentile, 3),
    }

    # Hysteresis state machine
    if prev_regime == Regime.TREND_UP:
        if er_val >= ER_TREND_EXIT and slope_pct > 0.0:
            return Regime.TREND_UP, details
    elif prev_regime == Regime.TREND_DOWN:
        if er_val >= ER_TREND_EXIT and slope_pct < -0.0:
            return Regime.TREND_DOWN, details
    else:
        trend_thresh = ER_TREND_ENTER if prev_regime is not None else ER_TREND_THRESHOLD
        if er_val >= trend_thresh:
            if slope_pct > SLOPE_MIN_PCT:
                return Regime.TREND_UP, details
            if slope_pct < -SLOPE_MIN_PCT:
                return Regime.TREND_DOWN, details

    if vol_percentile >= VOL_PERCENTILE_THRESHOLD:
        return Regime.VOLATILE, details

    # Persistent grind: a low efficiency ratio with a decisive EMA20 slope is
    # still a direction.
    if os.environ.get("BOT_REGIME_SLOPE") == "1" and abs(slope_pct) >= SLOPE_MIN_PCT * 4:
        return (Regime.TREND_UP, details) if slope_pct > 0 else (Regime.TREND_DOWN, details)

    return Regime.RANGE, details

    return Regime.RANGE, details


REGIME_LABELS = {
    Regime.TREND_UP: "Trending Up",
    Regime.TREND_DOWN: "Trending Down",
    Regime.RANGE: "Range-bound",
    Regime.VOLATILE: "High Volatility",
}
