"""Market data provider abstraction.

Add a new data source by subclassing DataProvider and registering it in
app.data.factory. All providers return the canonical bar DataFrame:
tz-aware UTC DatetimeIndex + open/high/low/close/volume columns.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from app.core.domain import Quote
from app.core.logging import applog

BAR_COLUMNS = ["open", "high", "low", "close", "volume"]

TIMEFRAMES: dict[str, timedelta] = {
    "1Min": timedelta(minutes=1),
    "5Min": timedelta(minutes=5),
    "15Min": timedelta(minutes=15),
    "1Day": timedelta(days=1),
}


def timeframe_delta(timeframe: str) -> timedelta:
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"Unsupported timeframe {timeframe!r}; expected one of {list(TIMEFRAMES)}")
    return TIMEFRAMES[timeframe]


def empty_bars() -> pd.DataFrame:
    df = pd.DataFrame(columns=BAR_COLUMNS)
    df.index = pd.DatetimeIndex([], tz="UTC", name="ts")
    return df


def normalize_bars(df: pd.DataFrame) -> pd.DataFrame:
    """Coerce an arbitrary OHLCV frame into the canonical shape."""
    if df is None or df.empty:
        return empty_bars()
    out = df.copy()
    out.columns = [str(c).lower() for c in out.columns]
    out = out[[c for c in BAR_COLUMNS if c in out.columns]]
    for col in BAR_COLUMNS:
        if col not in out.columns:
            out[col] = 0.0
    out = out[BAR_COLUMNS].apply(pd.to_numeric, errors="coerce").astype(float)
    # OHLC validity: drop non-finite / non-positive / internally inconsistent
    # bars instead of feeding them to indicators (a single bad print with
    # high<low or close=0 poisons ATR/VWAP and stop geometry downstream).
    before = len(out)
    o, h, lo, c, v = out["open"], out["high"], out["low"], out["close"], out["volume"]
    valid = (
        np.isfinite(out[BAR_COLUMNS]).all(axis=1)
        & (o > 0) & (h > 0) & (lo > 0) & (c > 0) & (v >= 0)
        & (h >= lo) & (h >= o) & (h >= c) & (lo <= o) & (lo <= c)
    )
    out = out[valid]
    if len(out) < before:
        applog.warning("data", f"dropped {before - len(out)} invalid OHLCV bar(s)")
    if out.empty:
        return empty_bars()
    idx = pd.DatetimeIndex(out.index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    out.index = idx
    out.index.name = "ts"
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out


def bars_stale(df: pd.DataFrame, now: datetime, max_age_minutes: float) -> bool:
    """True when the last intraday bar is older than max_age vs `now`."""
    if df is None or df.empty or max_age_minutes <= 0:
        return False
    last = df.index[-1]
    last = last.tz_localize("UTC") if last.tzinfo is None else last.tz_convert("UTC")
    ref = now if now.tzinfo else now.replace(tzinfo=pd.Timestamp.now(tz="UTC").tzinfo)
    age_min = (pd.Timestamp(ref) - last).total_seconds() / 60.0
    return age_min > max_age_minutes


def resample_bars(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    """Aggregate 1Min bars up to a coarser timeframe."""
    if df.empty or timeframe == "1Min":
        return df
    delta = timeframe_delta(timeframe)
    agg = df.resample(delta, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    return agg.dropna(subset=["open"])


class DataProvider(ABC):
    """Abstract market data source."""

    name: str = "abstract"

    @abstractmethod
    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1Min",
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Historical/latest bars in canonical form."""

    @abstractmethod
    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Latest price snapshot per symbol."""

    async def get_bars_multi(
        self,
        symbols: list[str],
        timeframe: str = "1Min",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Batched bars fetch; default loops get_bars (providers may override)."""
        out: dict[str, pd.DataFrame] = {}
        for symbol in symbols:
            out[symbol.upper()] = await self.get_bars(symbol, timeframe, start=start, end=end)
        return out

    async def close(self) -> None:  # pragma: no cover - default no-op
        return None
