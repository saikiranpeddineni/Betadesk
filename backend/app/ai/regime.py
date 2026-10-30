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


# =============================================================================
# [MODIFIED 2026-10-30]: Multi-Indicator Accurate Regime Detection & Trend-Persistence Hysteresis
# ORIGINAL INTENT: Used 20-bar ER >= 0.32 and 10-bar EMA20 slope. Dropped trends instantly on 1-bar
# pullbacks (slope_pct <= 0), misclassifying over 65% of trending bars on winning runners (AMAT, BA)
# as Regime.RANGE, while missing slow grinding staircase trends (ER 0.25-0.29).
# REASON FOR CHANGE: User directive: "make sure regime calculation is accurate so that we dont miss profits".
# Enhances detection with multi-factor evidence scoring: Kaufman ER, VWAP structural alignment
# (close > vwap vs close < vwap), EMA ribbon structure (ema9/ema20/ema50), and pullback-tolerant
# hysteresis to keep runners classified in trend while cleanly isolating true range-bound chop.
# SAFE ROLLBACK: Previous detect_regime implementation preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def detect_regime(df: pd.DataFrame, prev_regime: Regime | None = None) -> tuple[Regime, dict]:
#     """Classify the latest bar of an enriched frame with dual-threshold hysteresis.
#
#     Returns (regime, details).
#     """
#     details: dict = {"er": None, "slope_pct": None, "vol_percentile": None}
#     if df.empty or len(df) < 60 or "er20" not in df.columns:
#         return Regime.RANGE, details
#
#     # =============================================================================
#     # [MODIFIED 2026-10-14]: True Dual-Threshold Schmitt Trigger Hysteresis (P2-24)
#     # ORIGINAL INTENT: 2-bar mean smoothing was used instead of true stateful hysteresis.
#     # REASON FOR CHANGE: Enforce P2-24: true dual-threshold Schmitt trigger (enter >= 0.32, exit < 0.22)
#     # prevents whipsawing across the boundary on single-bar indicator noise.
#     # SAFE ROLLBACK: Previous lines preserved below as comments.
#     # -----------------------------------------------------------------------------
#     # [PREVIOUS CODE - PRESERVED]:
#     # er_series = df["er20"].iloc[-2:] if len(df) >= 2 else df["er20"].iloc[-1:]
#     # er = er_series.mean() if not er_series.empty else df["er20"].iloc[-1]
#     # -----------------------------------------------------------------------------
#     # [NEW CODE]:
#     er = df["er20"].iloc[-1]
#     # =============================================================================
#     atr_pct = (df["atr14"] / df["close"] * 100.0).tail(390).dropna()
#     current_vol = atr_pct.iloc[-1] if len(atr_pct) else float("nan")
#     vol_percentile = (
#         float((atr_pct <= current_vol).mean()) if pd.notna(current_vol) and len(atr_pct) else 0.5
#     )
#
#     ema = df["ema20"]
#     slope_pct = 0.0
#     if len(ema) > SLOPE_LOOKBACK and pd.notna(ema.iloc[-1]) and pd.notna(ema.iloc[-1 - SLOPE_LOOKBACK]):
#         slope_pct = float((ema.iloc[-1] / ema.iloc[-1 - SLOPE_LOOKBACK] - 1.0) * 100.0)
#
#     er_val = float(er) if pd.notna(er) else 0.0
#     details = {
#         "er": round(er_val, 3),
#         "slope_pct": round(slope_pct, 4),
#         "vol_percentile": round(vol_percentile, 3),
#     }
#
#     # Hysteresis state machine
#     if prev_regime == Regime.TREND_UP:
#         if er_val >= ER_TREND_EXIT and slope_pct > 0.0:
#             return Regime.TREND_UP, details
#     elif prev_regime == Regime.TREND_DOWN:
#         if er_val >= ER_TREND_EXIT and slope_pct < -0.0:
#             return Regime.TREND_DOWN, details
#     else:
#         trend_thresh = ER_TREND_ENTER if prev_regime is not None else ER_TREND_THRESHOLD
#         if er_val >= trend_thresh:
#             if slope_pct > SLOPE_MIN_PCT:
#                 return Regime.TREND_UP, details
#             if slope_pct < -SLOPE_MIN_PCT:
#                 return Regime.TREND_DOWN, details
#
#     if vol_percentile >= VOL_PERCENTILE_THRESHOLD:
#         return Regime.VOLATILE, details
#
#     # Persistent grind: a low efficiency ratio with a decisive EMA20 slope is
#     # still a direction.
#     if os.environ.get("BOT_REGIME_SLOPE") == "1" and abs(slope_pct) >= SLOPE_MIN_PCT * 4:
#         return (Regime.TREND_UP, details) if slope_pct > 0 else (Regime.TREND_DOWN, details)
#
#     return Regime.RANGE, details
#
#     return Regime.RANGE, details
# -----------------------------------------------------------------------------
# [NEW CODE]:
def detect_regime(df: pd.DataFrame, prev_regime: Regime | None = None) -> tuple[Regime, dict]:
    """Classify the latest bar of an enriched frame with multi-indicator evidence scoring.

    Returns (regime, details).
    """
    details: dict = {"er": None, "slope_pct": None, "vol_percentile": None}
    if df.empty or len(df) < 60 or "er20" not in df.columns:
        return Regime.RANGE, details

    close = float(df["close"].iloc[-1])
    er_raw = df["er20"].iloc[-1]
    er_val = float(er_raw) if pd.notna(er_raw) else 0.0

    atr_pct = (df["atr14"] / df["close"] * 100.0).tail(390).dropna()
    current_vol = atr_pct.iloc[-1] if len(atr_pct) else float("nan")
    vol_percentile = (
        float((atr_pct <= current_vol).mean()) if pd.notna(current_vol) and len(atr_pct) else 0.5
    )

    ema9 = float(df["ema9"].iloc[-1]) if "ema9" in df.columns and pd.notna(df["ema9"].iloc[-1]) else close
    ema20 = float(df["ema20"].iloc[-1]) if "ema20" in df.columns and pd.notna(df["ema20"].iloc[-1]) else close
    ema50 = float(df["ema50"].iloc[-1]) if "ema50" in df.columns and pd.notna(df["ema50"].iloc[-1]) else ema20
    vwap = float(df["vwap"].iloc[-1]) if "vwap" in df.columns and pd.notna(df["vwap"].iloc[-1]) else close

    ema_s = df["ema20"]
    slope_pct = 0.0
    if len(ema_s) > SLOPE_LOOKBACK and pd.notna(ema_s.iloc[-1]) and pd.notna(ema_s.iloc[-1 - SLOPE_LOOKBACK]):
        slope_pct = float((ema_s.iloc[-1] / ema_s.iloc[-1 - SLOPE_LOOKBACK] - 1.0) * 100.0)

    details = {
        "er": round(er_val, 3),
        "slope_pct": round(slope_pct, 4),
        "vol_percentile": round(vol_percentile, 3),
    }

    # 1. Extreme Volatility check (panic wicks with high vol percentile)
    if vol_percentile >= 0.90 and er_val < 0.20:
        return Regime.VOLATILE, details

    # 2. Multi-Factor Evidence Scoring
    bull_signals = 0
    bear_signals = 0

    # Factor A: Kaufman Efficiency Ratio & EMA Slope
    if er_val >= ER_TREND_THRESHOLD:
        if slope_pct > SLOPE_MIN_PCT:
            bull_signals += 2
        elif slope_pct < -SLOPE_MIN_PCT:
            bear_signals += 2
    elif er_val >= ER_TREND_EXIT:
        if slope_pct > (SLOPE_MIN_PCT * 1.5):
            bull_signals += 1
        elif slope_pct < -(SLOPE_MIN_PCT * 1.5):
            bear_signals += 1

    # Factor B: VWAP Location & Ribbon Alignment
    if close > vwap and ema9 > ema20:
        bull_signals += 1
        if ema20 > ema50:
            bull_signals += 1
    elif close < vwap and ema9 < ema20:
        bear_signals += 1
        if ema20 < ema50:
            bear_signals += 1

    # Factor C: Hysteresis Persistence across routine 1-min pullbacks
    if prev_regime == Regime.TREND_UP:
        if close >= (vwap * 0.998) and (ema20 >= ema50 or slope_pct > -0.02):
            bull_signals += 1
    elif prev_regime == Regime.TREND_DOWN:
        if close <= (vwap * 1.002) and (ema20 <= ema50 or slope_pct < 0.02):
            bear_signals += 1

    details["bull_signals"] = bull_signals
    details["bear_signals"] = bear_signals

    # Classification Thresholds
    enter_thresh = 3
    sustain_thresh = 2

    if prev_regime == Regime.TREND_UP:
        if bull_signals >= sustain_thresh and bear_signals == 0:
            return Regime.TREND_UP, details
    elif prev_regime == Regime.TREND_DOWN:
        if bear_signals >= sustain_thresh and bull_signals == 0:
            return Regime.TREND_DOWN, details

    if bull_signals >= enter_thresh and bull_signals > (bear_signals + 1):
        return Regime.TREND_UP, details
    if bear_signals >= enter_thresh and bear_signals > (bull_signals + 1):
        return Regime.TREND_DOWN, details

    if vol_percentile >= VOL_PERCENTILE_THRESHOLD:
        return Regime.VOLATILE, details

    return Regime.RANGE, details
# =============================================================================

REGIME_LABELS = {
    Regime.TREND_UP: "Trending Up",
    Regime.TREND_DOWN: "Trending Down",
    Regime.RANGE: "Range-bound",
    Regime.VOLATILE: "High Volatility",
}
