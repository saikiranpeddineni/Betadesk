"""Feature engineering for the ML signal model.

Features are derived from the standard enriched indicator frame so the exact
same computation feeds live inference, backtests and training -- no
train/serve skew.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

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
    if df is None or df.empty:
        return df.copy() if df is not None else pd.DataFrame()
    if isinstance(df.index, pd.DatetimeIndex) and df.index.tz is None:
        df = df.copy()
        df.index = df.index.tz_localize("UTC")  # enrich() requires tz-aware
    out = df if is_enriched(df) else enrich(df)
    out = out.copy()

    # Non-positive / non-finite close is missing data, not a divisor:
    # macd/atr features become NaN and the gate fails closed downstream.
    close = pd.to_numeric(out["close"], errors="coerce")
    close = close.where(np.isfinite(close) & (close > 0))
    out["macd_hist_norm"] = pd.to_numeric(out["macd_hist"], errors="coerce") / close * 1000.0
    out["atr_pct"] = pd.to_numeric(out["atr14"], errors="coerce") / close * 100.0

    if isinstance(out.index, pd.DatetimeIndex):
        # Naive indexes are treated as UTC, matching extract_premarket_levels;
        # tz_convert on a naive index used to crash the ML gate outright.
        idx = out.index.tz_localize("UTC") if out.index.tz is None else out.index
        et_index = idx.tz_convert(ET)
        minute = (et_index.hour * 60 + et_index.minute) - (9 * 60 + 30)
        minute = np.clip(minute, 0, SESSION_MINUTES - 1)
        out["minute_sin"] = np.sin(2.0 * np.pi * minute / SESSION_MINUTES)
        out["minute_cos"] = np.cos(2.0 * np.pi * minute / SESSION_MINUTES)
        out["day_progress"] = minute / SESSION_MINUTES
    else:
        # No usable timestamps: time features stay NaN so the gate fails
        # closed instead of inventing a session position.
        out["minute_sin"] = np.nan
        out["minute_cos"] = np.nan
        out["day_progress"] = np.nan
    # inf (zero/negative close, degenerate indicators) is missing data,
    # not a feature value: NaN makes latest_feature_row / score_action
    # fail closed, inf used to sail through isna() checks into the model.
    out[FEATURE_COLUMNS] = out[FEATURE_COLUMNS].replace([np.inf, -np.inf], np.nan)
    return out


def latest_feature_row(df: pd.DataFrame) -> pd.Series | None:
    """Feature vector for the most recent bar, or None during warmup."""
    try:
        feats = compute_features(df)
    except (KeyError, TypeError, ValueError):
        return None  # malformed frame: fail closed, never crash the gate
    if feats.empty or not all(c in feats.columns for c in FEATURE_COLUMNS):
        return None
    row = feats.iloc[-1]
    values = row[FEATURE_COLUMNS].to_numpy(dtype=float)
    if not np.all(np.isfinite(values)):
        return None
    return row


def build_training_set(
    df: pd.DataFrame,
    horizon_bars: int = 15,
    threshold_pct: float = 0.10,
) -> tuple[pd.DataFrame, pd.Series]:
    """Supervised dataset: features at bar t, first-hit label over t+1..t+horizon.

    Label mapping (multiclass):
      1: upside target (+threshold_pct) hit before downside target/stop
     -1: downside target hit before upside target/stop
      0: stop hit first, both targets in one bar (path unknowable from
         OHLC), session ended, or neither target reached

    The old label used forward max/min over the whole horizon and let the
    short assignment overwrite the long one, so a bar range that touched
    both targets was always labeled short regardless of which side hit
    first -- a systematic short bias in training data. It also let the
    label window run across the overnight gap into the next session.
    Features at t use only bars <= t (indicators are causal); the label
    window starts at t+1.
    """
    if horizon_bars < 1 or threshold_pct <= 0:
        raise ValueError("horizon_bars >= 1 and threshold_pct > 0 required")
    if df is None or df.empty:
        return pd.DataFrame(columns=FEATURE_COLUMNS), pd.Series(dtype=int)
    feats = compute_features(df)
    if feats.empty or not all(c in feats.columns for c in FEATURE_COLUMNS):
        return pd.DataFrame(columns=FEATURE_COLUMNS), pd.Series(dtype=int)
    if isinstance(feats.index, pd.DatetimeIndex) and not feats.index.is_monotonic_increasing:
        feats = feats.sort_index()

    close = feats["close"].to_numpy(dtype=float)
    high = feats["high"].to_numpy(dtype=float)
    low = feats["low"].to_numpy(dtype=float)
    atr_pct = feats["atr_pct"].to_numpy(dtype=float)
    if isinstance(feats.index, pd.DatetimeIndex):
        idx = feats.index.tz_localize("UTC") if feats.index.tz is None else feats.index
        session = idx.tz_convert(ET).date
    else:
        session = np.zeros(len(feats), dtype=int)

    target = threshold_pct / 100.0
    n = len(feats)
    label = np.zeros(n, dtype=int)
    usable = np.zeros(n, dtype=bool)
    for t in range(n - horizon_bars):
        # Truncated-horizon rows are excluded outright: if the full
        # t+1..t+horizon window does not fit inside t's session, the
        # label would be a fabricated "chop" (session ended) rather
        # than an observed outcome, biasing training toward class 0
        # for every late-session bar.
        if session[t + horizon_bars] != session[t]:
            continue
        c = close[t]
        if not np.isfinite(c) or c <= 0 or not np.isfinite(atr_pct[t]) or atr_pct[t] <= 0:
            continue
        if not (np.isfinite(high[t]) and np.isfinite(low[t])) or high[t] < low[t]:
            continue
        stop_dist = 1.5 * (atr_pct[t] / 100.0)
        up_target, down_target = c * (1.0 + target), c * (1.0 - target)
        long_stop, short_stop = c * (1.0 - stop_dist), c * (1.0 + stop_dist)
        usable[t] = True
        long_dead = short_dead = False
        for k in range(t + 1, t + horizon_bars + 1):
            if session[k] != session[t]:
                break  # intraday label: never across the overnight gap
            hi, lo = high[k], low[k]
            if not (np.isfinite(hi) and np.isfinite(lo)) or hi < lo or lo <= 0:
                usable[t] = False
                break
            long_hit, short_hit = hi >= up_target, lo <= down_target
            # Each direction has its own stop: an upside stop-out is the
            # short failing, not the long (and vice versa).
            long_stopped, short_stopped = lo <= long_stop, hi >= short_stop
            if long_hit and short_hit:
                break  # both targets in one bar: order unknowable -> chop
            if long_hit and not long_dead and not long_stopped:
                label[t] = 1
                break
            if short_hit and not short_dead and not short_stopped:
                label[t] = -1
                break
            long_dead = long_dead or long_stopped or long_hit
            short_dead = short_dead or short_stopped or short_hit
            if long_dead and short_dead:
                break

    X = feats[FEATURE_COLUMNS]
    mask = usable & np.isfinite(X.to_numpy(dtype=float)).all(axis=1)
    return X[mask], pd.Series(label[mask], index=feats.index[mask], dtype=int)
