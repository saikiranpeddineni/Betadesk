"""DataManager -- the engine's single window onto market data.

Wraps the active provider with rolling in-memory frames, closed-bar
detection, timeframe resampling, quote fallbacks and the SQLite history
cache used by backtests and ML training.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

import pandas as pd

from app.core.domain import Quote
from app.core.logging import applog
from app.data.base import DataProvider, empty_bars, resample_bars, timeframe_delta
from app.data.store import BarCache
from app.data.synthetic import SyntheticProvider

CLOSED_BAR_GRACE_SEC = 3.0


def make_provider(name: str, settings) -> DataProvider:  # noqa: ANN001
    """Data provider factory. Register new providers here."""
    if name == "synthetic":
        return SyntheticProvider()
    if name == "yahoo":
        from app.data.yahoo import YahooProvider

        return YahooProvider()
    if name == "alpaca":
        from app.data.alpaca_data import AlpacaDataProvider

        return AlpacaDataProvider(settings.alpaca_api_key, settings.alpaca_api_secret,
                                  feed=getattr(settings, "alpaca_data_feed", "iex"))
    raise ValueError(f"Unknown data provider {name!r}")


class DataManager:
    def __init__(self, provider: DataProvider, cache_path: Path, max_rows: int = 3000) -> None:
        self.provider = provider
        self.cache = BarCache(cache_path)
        self.max_rows = max_rows
        self.offline = False   # True = serve exclusively from cache, never call provider
        self._frames: dict[str, pd.DataFrame] = {}
        self._last_closed_ts: dict[str, pd.Timestamp] = {}

    @property
    def is_synthetic(self) -> bool:
        return isinstance(self.provider, SyntheticProvider)

    @property
    def provider_key(self) -> str:
        """Cache provenance key; Alpaca IEX/SIP bars must never blend."""
        feed = getattr(self.provider, "feed", None)
        return f"{self.provider.name}:{feed}" if feed else self.provider.name

    # ---- live rolling frames ----

    async def warmup(self, symbols: list[str], lookback_bars: int = 800) -> None:
        if not symbols:
            return
        # ONE batched request for all symbols when the provider supports it
        if hasattr(self.provider, "get_bars_multi"):
            try:
                # Synthetic bars follow a virtual clock; a real-time start window
                # would regenerate the full session (future bars) and poison
                # last_closed_ts, silencing every later "fresh bar" poll.
                start = None if self.is_synthetic else datetime.now(UTC) - timedelta(days=4)
                batch = await self.provider.get_bars_multi(symbols, "1Min", start=start)
                missing = [s.upper() for s in symbols
                           if batch.get(s.upper()) is None or batch[s.upper()].empty]
                if missing and len(missing) < len(symbols):
                    applog.warning("data", f"batch warmup missing {missing}; fetching per-symbol")
                    fetched = await asyncio.gather(
                        *(self.provider.get_bars(s, "1Min", limit=lookback_bars) for s in missing),
                        return_exceptions=True)
                    for sym, df_m in zip(missing, fetched, strict=True):
                        if not isinstance(df_m, Exception) and df_m is not None and not df_m.empty:
                            batch[sym] = df_m
                elif missing:
                    raise RuntimeError("batch warmup returned no bars")
                for symbol in symbols:
                    symbol = symbol.upper()
                    df = batch.get(symbol)
                    if df is None or df.empty:
                        df = empty_bars()
                    if len(df) > lookback_bars:
                        df = df.iloc[-lookback_bars:]
                    self._frames[symbol] = df
                    closed = self._closed_slice(df)
                    if not closed.empty:
                        self._last_closed_ts[symbol] = closed.index[-1]
                    applog.info("data", f"{symbol}: warmed up with {len(df)} bars ({self.provider.name})")
                return
            except Exception as exc:  # noqa: BLE001 - fall back to per-symbol below
                applog.warning("data", f"batch warmup failed ({exc}); falling back per-symbol")
        # Parallel per-symbol fallback (was sequential: N x latency).
        results = await asyncio.gather(
            *(self.provider.get_bars(s.upper(), "1Min", limit=lookback_bars) for s in symbols),
            return_exceptions=True)
        for symbol, df in zip(symbols, results, strict=True):
            symbol = symbol.upper()
            if isinstance(df, Exception) or df is None:
                applog.error("data", f"{symbol}: warmup failed: {df}")
                df = empty_bars()
            self._frames[symbol] = df
            closed = self._closed_slice(df)
            if not closed.empty:
                self._last_closed_ts[symbol] = closed.index[-1]
            applog.info("data", f"{symbol}: warmed up with {len(df)} bars ({self.provider.name})")

    def _closed_slice(self, df: pd.DataFrame) -> pd.DataFrame:
        """Bars whose 1-minute window has fully elapsed (synthetic bars are always closed)."""
        if df.empty or self.is_synthetic:
            return df
        cutoff = pd.Timestamp(datetime.now(UTC) - timedelta(seconds=60 + CLOSED_BAR_GRACE_SEC))
        return df[df.index <= cutoff]

    async def poll(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        """Fetch newest bars; return {symbol: frame_of_newly_closed_bars}."""
        if self.is_synthetic:
            for symbol in symbols:
                self.provider._ensure(symbol)  # type: ignore[attr-defined]
            self.provider.advance()  # type: ignore[attr-defined]

        new_closed: dict[str, pd.DataFrame] = {}
        # ONE batched request per tick instead of one request per symbol --
        # a 14-symbol watchlist polled every 5s was ~170 req/min on its own.
        # Synthetic bars follow a virtual clock; a real-time window would
        # filter them away outside market hours, so only pass start for
        # real-time providers.
        if self.is_synthetic:
            window_start = None
        else:
            window_start = datetime.now(UTC) - timedelta(minutes=150)
            seen = [self._last_closed_ts[s.upper()] for s in symbols
                    if s.upper() in self._last_closed_ts]
            if seen:
                # Poll gap recovery: fetch from the oldest last-closed bar
                # (bounded to 5 days) instead of a fixed 150m window.
                gap_start = min(seen).to_pydatetime() - timedelta(minutes=5)
                floor = datetime.now(UTC) - timedelta(days=5)
                window_start = min(window_start, max(gap_start, floor))
        try:
            tails = await self.provider.get_bars_multi(list(symbols), "1Min", start=window_start)
        except Exception as exc:  # noqa: BLE001
            applog.warning("data", f"batch poll failed: {exc}")
            tails = {}
        for symbol in symbols:
            symbol = symbol.upper()
            tail = tails.get(symbol)
            if tail is None or tail.empty:
                continue
            tail = tail.iloc[-self.max_rows:]  # keep full gap recovery, bounded by frame cap
            current = self._frames.get(symbol, empty_bars())
            merged = pd.concat([current, tail])
            merged = merged[~merged.index.duplicated(keep="last")].sort_index()
            if len(merged) > self.max_rows:
                merged = merged.iloc[-self.max_rows :]
            self._frames[symbol] = merged

            closed = self._closed_slice(merged)
            if closed.empty:
                continue
            last_seen = self._last_closed_ts.get(symbol)
            fresh = closed if last_seen is None else closed[closed.index > last_seen]
            if not fresh.empty:
                self._last_closed_ts[symbol] = closed.index[-1]
                new_closed[symbol] = fresh
        return new_closed

    def frame(self, symbol: str, timeframe: str = "1Min", limit: int | None = None) -> pd.DataFrame:
        df = self._frames.get(symbol.upper(), empty_bars())
        if timeframe != "1Min":
            df = resample_bars(df, timeframe)
            if not df.empty and not self.is_synthetic:
                # Drop only a still-forming last bucket; a completed final
                # bucket (e.g. after close) must be kept.
                bucket_end = df.index[-1] + timeframe_delta(timeframe)
                cutoff = pd.Timestamp(datetime.now(UTC) - timedelta(seconds=CLOSED_BAR_GRACE_SEC))
                if bucket_end > cutoff:
                    df = df.iloc[:-1]
        elif not self.is_synthetic and not df.empty:
            # Exclude the currently-forming minute bar so strategies only ever
            # see closed bars (matches backtest semantics).
            df = self._closed_slice(df)
        if limit:
            df = df.iloc[-limit:]
        return df

    def last_bar_age_minutes(self, symbol: str, now: datetime | None = None) -> float | None:
        df = self._frames.get(symbol.upper())
        if df is None or df.empty:
            return None
        last = df.index[-1]
        last = last.tz_localize(UTC) if last.tzinfo is None else last.tz_convert(UTC)
        ref = now or datetime.now(UTC)
        ref = ref.replace(tzinfo=UTC) if ref.tzinfo is None else ref
        return (pd.Timestamp(ref) - last).total_seconds() / 60.0

    def is_stale(self, symbol: str, max_age_minutes: float = 10.0,
                 now: datetime | None = None) -> bool:
        if self.is_synthetic:
            return False
        age = self.last_bar_age_minutes(symbol, now)
        if age is None:
            return True  # no frame at all is stale, not fresh
        return age > max_age_minutes

    def last_price(self, symbol: str) -> float | None:
        df = self._frames.get(symbol.upper())
        if df is None or df.empty:
            return None
        return float(df["close"].iloc[-1])

    def last_prices(self, symbols: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        for symbol in symbols:
            price = self.last_price(symbol)
            if price is not None:
                out[symbol.upper()] = price
        return out

    async def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        try:
            quotes = await self.provider.get_quotes(symbols)
        except Exception as exc:  # noqa: BLE001
            applog.warning("data", f"quotes failed: {exc}")
            quotes = {}
        # Fall back to the rolling frame for anything the provider missed
        for symbol in symbols:
            symbol = symbol.upper()
            if symbol not in quotes:
                price = self.last_price(symbol)
                if price is not None:
                    frame = self._frames.get(symbol.upper())
                    ts = frame.index[-1].to_pydatetime() if frame is not None and not frame.empty else datetime.now(UTC)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=UTC)
                    # volume = session-to-date frame volume; bid/ask unknown (None).
                    vol = 0.0
                    if frame is not None and not frame.empty:
                        et_dates = frame.index.tz_convert(ZoneInfo("America/New_York")).date
                        vol = float(frame.loc[et_dates == et_dates[-1], "volume"].sum())
                    quotes[symbol] = Quote(symbol=symbol, price=round(price, 4),
                                           volume=vol, ts=ts)
        return quotes

    # ---- deep history (backtests / ML training) ----

    @staticmethod
    def _span_ok(cached: pd.DataFrame, start: datetime, end: datetime, timeframe: str) -> bool:
        """Session-aware coverage: cached must reach the first/last expected
        session bars in [start, end], tolerating overnight/weekend gaps."""
        if cached.empty:
            return False
        delta = timeframe_delta(timeframe)
        tol = delta * 3
        et = ZoneInfo("America/New_York")
        s_utc = start if start.tzinfo else start.replace(tzinfo=UTC)
        e_utc = end if end.tzinfo else end.replace(tzinfo=UTC)
        if timeframe == "1Day":
            first_expected = pd.Timestamp(s_utc)
            last_expected = pd.Timestamp(e_utc) - delta
        else:
            # First session open at/after start; last session bar before end.
            d = s_utc.astimezone(et).date()
            while True:
                open_et = datetime(d.year, d.month, d.day, 9, 30, tzinfo=et)
                if d.weekday() < 5 and open_et.astimezone(UTC) + timedelta(hours=6, minutes=30) > s_utc:
                    break
                d += timedelta(days=1)
            first_expected = pd.Timestamp(max(s_utc, open_et.astimezone(UTC)))
            d2 = e_utc.astimezone(et).date()
            while True:
                close_et = datetime(d2.year, d2.month, d2.day, 16, 0, tzinfo=et)
                if d2.weekday() < 5 and close_et.astimezone(UTC) - timedelta(hours=6, minutes=30) < e_utc:
                    break
                d2 -= timedelta(days=1)
            last_bar = min(e_utc, close_et.astimezone(UTC)) - delta
            last_expected = pd.Timestamp(last_bar)
        return (cached.index[0] <= first_expected + tol
                and cached.index[-1] >= last_expected - tol)

    async def history(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        prefer_cache: bool = True,
    ) -> pd.DataFrame:
        """Range fetch with cache-first reads and automatic cache writes.

        Cached and fetched bars are merged (fetched wins on overlap);
        synthetic data is regenerated deterministically instead of cached.
        """
        symbol = symbol.upper()
        provider_key = self.provider_key
        if self.is_synthetic:
            return await self.provider.get_bars(symbol, timeframe, start=start, end=end)
        start = start if start.tzinfo else start.replace(tzinfo=UTC)
        end = end if end.tzinfo else end.replace(tzinfo=UTC)
        cached = await asyncio.to_thread(
            self.cache.query, symbol, timeframe, start, end, provider=provider_key)
        if self.offline:
            if not cached.empty and not self._span_ok(cached, start, end, timeframe):
                applog.debug("data", f"{symbol}: offline serving short slice ({len(cached)} bars)")
            return cached
        if prefer_cache and self._span_ok(cached, start, end, timeframe):
            return cached
        df = await self.provider.get_bars(symbol, timeframe, start=start, end=end)
        if df is None or df.empty:
            if not cached.empty:
                applog.warning("data", f"{symbol}: provider empty; serving {len(cached)} cached bars")
                return cached
            return df if df is not None else empty_bars()
        await asyncio.to_thread(self.cache.upsert, symbol, timeframe, df, provider=provider_key)
        if cached.empty:
            return df
        merged = pd.concat([cached, df])
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        return merged[(merged.index >= pd.Timestamp(start)) & (merged.index < pd.Timestamp(end))]

    async def close(self) -> None:
        await self.provider.close()
        self.cache.close()
