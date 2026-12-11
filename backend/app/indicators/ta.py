"""Vectorized technical indicators (pandas/numpy only, no native deps).

Bar DataFrame convention used across the platform:
  index   : tz-aware UTC DatetimeIndex (bar open time)
  columns : open, high, low, close, volume

`enrich()` appends the standard indicator set consumed by strategies and the
AI feature pipeline. It is idempotent and safe on short frames (NaN warmup).
"""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo("America/New_York")


# =============================================================================
# [MODIFIED 2026-10-07]: Premarket Session Level & Volume Extraction
# ORIGINAL INTENT: The system only computed session-wide indicators (e.g. session_vwap)
# across the entire calendar day without separating premarket (04:00-09:30 ET) from regular hours.
# REASON FOR CHANGE: Required for premarket analysis to track Premarket High (PMH),
# Premarket Low (PML), Premarket Volume, and Premarket VWAP for opening drive strategies.
# SAFE ROLLBACK: This is an additive function; rolling back is removing this block.
# -----------------------------------------------------------------------------
# [NEW CODE]:
def extract_premarket_levels(df: pd.DataFrame, session_date: date | None = None) -> dict[str, float | int | None]:
    """Extract key premarket auction & trading levels between 04:00 and 09:30 ET.

    Returns:
        dict with keys:
            pm_high: Highest high during 04:00 - 09:29:59 ET
            pm_low: Lowest low during 04:00 - 09:29:59 ET
            pm_volume: Cumulative volume traded in premarket
            pm_vwap: Volume-weighted average price of premarket action
            pm_bars: Number of 1-minute bars recorded in premarket
    """
    empty_result: dict[str, float | int | None] = {
        "pm_high": None,
        "pm_low": None,
        "pm_volume": 0.0,
        "pm_vwap": None,
        "pm_bars": 0,
    }
    if df is None or getattr(df, "empty", True):
        return empty_result
    if not {"high", "low", "close", "volume"}.issubset(df.columns):
        return empty_result

    idx = df.index
    if not isinstance(idx, pd.DatetimeIndex):
        return empty_result

    try:
        idx_utc = idx.tz_localize("UTC") if idx.tz is None else idx
        target_date = session_date or idx_utc[-1].tz_convert(ET).date()
        if isinstance(target_date, str):
            target_date = date.fromisoformat(target_date)
        # Binary-search the premarket window instead of building .date/.time
        # object arrays over the whole frame: this runs per symbol per tick
        # and was the backtest/live hot spot on multi-thousand-bar frames.
        start = pd.Timestamp(datetime.combine(target_date, time(4, 0)), tz=ET)
        end = pd.Timestamp(datetime.combine(target_date, time(9, 30)), tz=ET)
        if idx_utc.is_monotonic_increasing:
            lo = idx_utc.searchsorted(start.tz_convert(idx_utc.tz))
            hi = idx_utc.searchsorted(end.tz_convert(idx_utc.tz))
            pm_df = df.iloc[lo:hi]
        else:
            et_idx = idx_utc.tz_convert(ET)
            minutes = et_idx.hour * 60 + et_idx.minute
            pm_mask = (
                (et_idx.normalize() == pd.Timestamp(target_date, tz=ET))
                & (minutes >= 4 * 60) & (minutes < 9 * 60 + 30)
            )
            pm_df = df[pm_mask]
    except Exception:
        return empty_result

    if pm_df.empty:
        return empty_result

    high = pd.to_numeric(pm_df["high"], errors="coerce")
    low = pd.to_numeric(pm_df["low"], errors="coerce")
    close = pd.to_numeric(pm_df["close"], errors="coerce")
    vol = pd.to_numeric(pm_df["volume"], errors="coerce").fillna(0.0)

    pm_high = float(high.max()) if not high.dropna().empty else None
    pm_low = float(low.min()) if not low.dropna().empty else None
    pm_vol = float(vol.sum())

    typical = (high + low + close) / 3.0
    _last_close = close.dropna()
    pm_vwap = float((typical * vol).sum() / pm_vol) if pm_vol > 0 else (float(_last_close.iloc[-1]) if not _last_close.empty else None)
    if pm_vwap is not None and not np.isfinite(pm_vwap):
        pm_vwap = None
    if pm_high is not None and not np.isfinite(pm_high):
        pm_high = None
    if pm_low is not None and not np.isfinite(pm_low):
        pm_low = None

    return {
        "pm_high": pm_high,
        "pm_low": pm_low,
        "pm_volume": pm_vol,
        "pm_vwap": pm_vwap,
        "pm_bars": len(pm_df),
    }
# =============================================================================



def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI."""
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - 100.0 / (1.0 + rs)
    # avg_loss == 0 with gains = straight-up move -> 100. Flat series
    # (both zero) is neutral 50, not overbought 100.
    out = out.where(avg_loss != 0.0, np.where(avg_gain > 0.0, 100.0, 50.0))
    out[avg_gain.isna() | avg_loss.isna()] = np.nan
    return out


def macd(series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    fast_ema = series.ewm(span=fast, adjust=False).mean()
    slow_ema = series.ewm(span=slow, adjust=False).mean()
    line = fast_ema - slow_ema
    sig = line.ewm(span=signal, adjust=False).mean()
    return pd.DataFrame({"macd": line, "macd_signal": sig, "macd_hist": line - sig})


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder's ATR."""
    return true_range(df).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def bollinger(series: pd.Series, period: int = 20, num_std: float = 2.0) -> pd.DataFrame:
    mid = sma(series, period)
    std = series.rolling(period, min_periods=period).std(ddof=0)
    upper = mid + num_std * std
    lower = mid - num_std * std
    width = (upper - lower) / mid
    # Position of price within the bands: 0 = lower band, 1 = upper band
    span = (upper - lower).replace(0.0, np.nan)
    pos = (series - lower) / span
    return pd.DataFrame(
        {"bb_mid": mid, "bb_upper": upper, "bb_lower": lower, "bb_width": width, "bb_pos": pos}
    )


# =============================================================================
# [MODIFIED 2026-10-13]: Regular Trading Hours (RTH) Opening Bell VWAP Anchoring
# ORIGINAL INTENT: session = df.index.tz_convert(ET).date accumulated all volume from 04:00 AM premarket.
# When premarket trading occurred, thin off-hours auction volume permanently skewed regular session
# intraday VWAP (e.g. MSFT on 10-09 opened at 528 with 532.87 VWAP from premarket, causing false short entries).
# REASON FOR CHANGE: Reset VWAP at 09:30 ET opening bell so regular market hours have institutional RTH VWAP,
# while pre-09:30 bars maintain clean premarket auction VWAP.
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def session_vwap_bands(df: pd.DataFrame) -> pd.DataFrame:
#     """Volume-weighted average price and standard deviation dispersion bands anchored to ET date."""
#     high = pd.to_numeric(df["high"], errors="coerce")
#     low = pd.to_numeric(df["low"], errors="coerce")
#     close = pd.to_numeric(df["close"], errors="coerce")
#     typical = (high + low + close) / 3.0
#     vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
#     session = df.index.tz_convert(ET).date
#
#     pv_cum = (typical * vol).groupby(session).cumsum()
#     v_cum = vol.groupby(session).cumsum().replace(0.0, np.nan)
#     vwap = pv_cum / v_cum
#
#     p2v_cum = ((typical ** 2) * vol).groupby(session).cumsum()
#     variance = (p2v_cum / v_cum) - (vwap ** 2)
#     vwap_std = pd.Series(np.sqrt(np.maximum(variance.fillna(0.0), 0.0)), index=df.index)
#
#     return pd.DataFrame({
#         "vwap": vwap,
#         "vwap_std": vwap_std,
#         "vwap_upper_1": vwap + vwap_std,
#         "vwap_lower_1": vwap - vwap_std,
#         "vwap_upper_2": vwap + 2.0 * vwap_std,
#         "vwap_lower_2": vwap - 2.0 * vwap_std,
#     })
# -----------------------------------------------------------------------------
# [NEW CODE]:
def session_vwap_bands(df: pd.DataFrame) -> pd.DataFrame:
    """Volume-weighted average price and standard deviation dispersion bands anchored to ET date and RTH."""
    cols = ["vwap", "vwap_std", "vwap_upper_1", "vwap_lower_1",
            "vwap_upper_2", "vwap_lower_2"]
    if df is None or not {"high", "low", "close", "volume"}.issubset(
            getattr(df, "columns", [])) or not isinstance(df.index, pd.DatetimeIndex):
        idx = df.index if df is not None else pd.RangeIndex(0)
        return pd.DataFrame({c: pd.Series(np.nan, index=idx, dtype=float) for c in cols})
    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    close = pd.to_numeric(df["close"], errors="coerce")
    typical = (high + low + close) / 3.0
    vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)

    # Convention: naive index = UTC (tz_convert would raise otherwise).
    idx = df.index.tz_localize("UTC") if df.index.tz is None else df.index
    et_index = idx.tz_convert(ET)
    session_date = et_index.date
    # Three segments: premarket / RTH / after-hours. After-hours volume
    # previously accumulated into the RTH VWAP group (>=09:30).
    _mins = et_index.hour * 60 + et_index.minute
    segment = np.where(_mins < 9 * 60 + 30, 0, np.where(_mins < 16 * 60, 1, 2))
    session_group = [session_date, segment]

    pv_cum = (typical * vol).groupby(session_group).cumsum()
    v_cum = vol.groupby(session_group).cumsum().replace(0.0, np.nan)
    vwap = pv_cum / v_cum

    p2v_cum = ((typical ** 2) * vol).groupby(session_group).cumsum()
    variance = (p2v_cum / v_cum) - (vwap ** 2)
    vwap_std = pd.Series(np.sqrt(np.maximum(variance.fillna(0.0), 0.0)), index=df.index)

    return pd.DataFrame({
        "vwap": vwap,
        "vwap_std": vwap_std,
        "vwap_upper_1": vwap + vwap_std,
        "vwap_lower_1": vwap - vwap_std,
        "vwap_upper_2": vwap + 2.0 * vwap_std,
        "vwap_lower_2": vwap - 2.0 * vwap_std,
    })
# =============================================================================


def session_vwap(df: pd.DataFrame) -> pd.Series:
    """Volume-weighted average price anchored to each U.S. trading session (ET date)."""
    return session_vwap_bands(df)["vwap"]


def rolling_zscore(series: pd.Series, period: int = 20) -> pd.Series:
    mean = series.rolling(period, min_periods=period).mean()
    std = series.rolling(period, min_periods=period).std(ddof=0).replace(0.0, np.nan)
    return (series - mean) / std


def efficiency_ratio(series: pd.Series, period: int = 20) -> pd.Series:
    """Kaufman efficiency ratio: |net change| / sum(|bar changes|). 1 = perfect trend, 0 = noise."""
    change = (series - series.shift(period)).abs()
    volatility = series.diff().abs().rolling(period, min_periods=period).sum()
    return change / volatility.replace(0.0, np.nan)


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    """Append the standard indicator column set. Returns a frame ready for reads.

    Already-enriched frames are returned AS-IS (no copy) -- callers treat the
    result as read-only. This is the hot path for replays (once per symbol per
    tick); skipping the copy removes a large share of replay runtime.
    """
    if df is None or df.empty or is_enriched(df):
        return df
    out = df.copy()
    close = out["close"]

    out["ema9"] = ema(close, 9)
    out["ema20"] = ema(close, 20)
    out["ema50"] = ema(close, 50)
    out["rsi14"] = rsi(close, 14)
    out["rsi2"] = rsi(close, 2)
    # =============================================================================
    # [MODIFIED 2026-10-21]: Idempotent Column Assignment for MACD and Bollinger
    # ORIGINAL INTENT: Used out.join(macd(close)) and out.join(bollinger(close, 20, 2.0)).
    # REASON FOR CHANGE: If is_enriched(df) returned False on an already partially-enriched
    # frame (e.g., when the latest tick had a NaN EMA), .join() threw ValueError:
    # "columns overlap but no suffix specified: Index(['macd', 'macd_signal', 'macd_hist'])".
    # Direct column assignment makes re-enriching completely idempotent and crash-proof.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # out = out.join(macd(close))
    # out["atr14"] = atr(out, 14)
    # out = out.join(bollinger(close, 20, 2.0))
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    macd_df = macd(close)
    for col in macd_df.columns:
        out[col] = macd_df[col]
    out["atr14"] = atr(out, 14)
    bb_df = bollinger(close, 20, 2.0)
    for col in bb_df.columns:
        out[col] = bb_df[col]
    # =============================================================================
    vwap_bands = session_vwap_bands(out)
    out["vwap"] = vwap_bands["vwap"]
    out["vwap_std"] = vwap_bands["vwap_std"]
    out["vwap_upper_1"] = vwap_bands["vwap_upper_1"]
    out["vwap_lower_1"] = vwap_bands["vwap_lower_1"]
    out["vwap_upper_2"] = vwap_bands["vwap_upper_2"]
    out["vwap_lower_2"] = vwap_bands["vwap_lower_2"]
    out["vwap_dist_pct"] = (close / out["vwap"] - 1.0) * 100.0
    out["vol_sma20"] = sma(out["volume"].astype(float), 20)
    out["vol_z"] = rolling_zscore(out["volume"].astype(float), 20)
    out["er20"] = efficiency_ratio(close, 20)
    out["ret_1"] = close.pct_change(1)
    out["ret_5"] = close.pct_change(5)
    out["ret_15"] = close.pct_change(15)
    out["ret_30"] = close.pct_change(30)
    out["ret_60"] = close.pct_change(60)
    out["ema9_dist_pct"] = (close / out["ema9"] - 1.0) * 100.0
    out["ema20_dist_pct"] = (close / out["ema20"] - 1.0) * 100.0
    try:  # fingerprint so in-place bar mutation invalidates is_enriched
        out.attrs["_enrich_fp"] = _enrich_fingerprint(out)
    except Exception:
        pass
    return out


REQUIRED_ENRICHED_COLUMNS = (
    "ema9", "ema20", "ema50", "rsi14", "rsi2", "macd", "macd_signal",
    "macd_hist", "atr14", "bb_mid", "bb_upper", "bb_lower", "bb_pos",
    "bb_width", "vwap", "vwap_std", "vwap_upper_1", "vwap_lower_1",
    "vwap_upper_2", "vwap_lower_2", "vwap_dist_pct", "vol_sma20",
    "vol_z", "er20", "ret_1", "ret_5", "ret_15", "ret_30", "ret_60",
    "ema9_dist_pct", "ema20_dist_pct"
)


# =============================================================================
# [MODIFIED 2026-10-14]: Recompute Indicators on New Bars (P1-15)
# ORIGINAL INTENT: is_enriched only verified column existence. Appending a new bar
# with NaN indicator values caused is_enriched to return True, leaving the latest bar un-enriched.
# REASON FOR CHANGE: If the latest bar has NaN for core indicators (e.g. ema9), is_enriched returns
# False so enrich() recalculates indicators for the newest tick/bar.
# SAFE ROLLBACK: Original implementation preserved below as comment.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def is_enriched(df: pd.DataFrame) -> bool:
#     return all(c in df.columns for c in REQUIRED_ENRICHED_COLUMNS)
# -----------------------------------------------------------------------------
# [NEW CODE]:
def _enrich_fingerprint(df: pd.DataFrame):
    close = pd.to_numeric(df["close"], errors="coerce")
    def _tail_sum(col):
        if col not in df.columns or not len(df):
            return 0.0
        return float(pd.to_numeric(df[col], errors="coerce").tail(20).sum())
    return (len(df), str(df.index[-1]) if len(df) else "",
            float(close.iloc[-1]) if len(df) and pd.notna(close.iloc[-1]) else None,
            float(close.tail(20).sum()) if len(df) else 0.0,
            _tail_sum("high"), _tail_sum("low"), _tail_sum("volume"))


def is_enriched(df: pd.DataFrame) -> bool:
    if df is None or not all(c in df.columns for c in REQUIRED_ENRICHED_COLUMNS):
        return False
    if df.empty:
        return False
    fp = getattr(df, "attrs", {}).get("_enrich_fp")
    if fp is not None:
        try:
            if tuple(fp) != _enrich_fingerprint(df):
                return False  # bars mutated/appended in place since enrich
        except Exception:
            return False
    if pd.isna(df["ema9"].iloc[-1]):
        return False
    # Stale in-place updates leave NaN core indicators on the last bar
    # even when ema9 was pre-filled; check the warmup-complete set.
    if len(df) >= 20:
        for col in ("ema20", "rsi14", "atr14"):
            if pd.isna(df[col].iloc[-1]):
                return False
    return True
# =============================================================================
