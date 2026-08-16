"""Feature engineering for the ML signal model.

Features are derived from the standard enriched indicator frame so the exact
same computation feeds live inference, backtests and training -- no
train/serve skew.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from zoneinfo import ZoneInfo

from app.indicators.ta import enrich, is_enriched

ET = ZoneInfo("America/New_York")

FEATURE_COLUMNS = [
    "ret_1",
    "ret_5",
    "ret_15",
    "ret_30",
    "ret_60",
    "ema9_dist_pct",
    "ema20_dist_pct",
    "rsi14",
    "rsi2",
    "macd_hist_norm",
    "atr_pct",
    "vol_z",
    "vwap_dist_pct",
    "bb_pos",
    "bb_width",
    "er20",
    "minute_sin",
    "minute_cos",
    "day_progress",
]

SESSION_MINUTES = 390


def compute_features(df: pd.DataFrame) -> pd.DataFrame:
    """Append feature columns to an (enriched) bar frame."""
    if df.empty:
        return df.copy()
    out = df if is_enriched(df) else enrich(df)
    out = out.copy()

    close = out["close"]
    out["macd_hist_norm"] = out["macd_hist"] / close * 1000.0
    out["atr_pct"] = out["atr14"] / close * 100.0

    et_index = out.index.tz_convert(ET)
    minute = (et_index.hour * 60 + et_index.minute) - (9 * 60 + 30)
    minute = np.clip(minute, 0, SESSION_MINUTES - 1)
    out["minute_sin"] = np.sin(2.0 * np.pi * minute / SESSION_MINUTES)
    out["minute_cos"] = np.cos(2.0 * np.pi * minute / SESSION_MINUTES)
    out["day_progress"] = minute / SESSION_MINUTES
    return out


def latest_feature_row(df: pd.DataFrame) -> pd.Series | None:
    """Feature vector for the most recent bar, or None during warmup."""
    feats = compute_features(df)
    if feats.empty:
        return None
    row = feats.iloc[-1]
    if row[FEATURE_COLUMNS].isna().any():
        return None
    return row


def build_training_set(
    df: pd.DataFrame,
    horizon_bars: int = 15,
    threshold_pct: float = 0.10,
) -> tuple[pd.DataFrame, pd.Series]:
    """Supervised dataset: features at bar t.
    Label mapping (multiclass):
      1: Price hits target (`+threshold_pct`) without hitting stop (`-1.5 * atr`)
     -1: Price hits downside target without hitting upside stop
      0: Volatile/Choppy (hits stop first, or flat)
    """
    feats = compute_features(df)
    if feats.empty:
        return pd.DataFrame(columns=FEATURE_COLUMNS), pd.Series(dtype=int)

    # Use rolling window shifted to look ahead
    # Note: min_periods=1 ensures we get values even at the end of the frame
    fwd_max = feats["high"].rolling(horizon_bars, min_periods=1).max().shift(-horizon_bars)
    fwd_min = feats["low"].rolling(horizon_bars, min_periods=1).min().shift(-horizon_bars)

    max_ret = fwd_max / feats["close"] - 1.0
    min_ret = fwd_min / feats["close"] - 1.0

    target_up = threshold_pct / 100.0
    target_down = -threshold_pct / 100.0
    
    # 1.5 * atr_pct is the stop loss distance
    stop_dist = 1.5 * (feats["atr_pct"] / 100.0)

    # Long success: hits upside target, and min_ret never drops below the stop distance
    long_success = (max_ret >= target_up) & (min_ret > -stop_dist)
    
    # Short success: hits downside target, and max_ret never exceeds the upside stop distance
    short_success = (min_ret <= target_down) & (max_ret < stop_dist)

    label = pd.Series(0, index=feats.index, dtype=int)
    label[long_success] = 1
    label[short_success] = -1

    X = feats[FEATURE_COLUMNS]
    # Mask out rows with missing features or missing forward returns (at the end of the frame)
    mask = ~(X.isna().any(axis=1) | fwd_max.isna())
    return X[mask], label[mask]
