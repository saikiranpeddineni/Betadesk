"""DataManager -- the engine's single window onto market data.

Wraps the active provider with rolling in-memory frames, closed-bar
detection, timeframe resampling, quote fallbacks and the SQLite history
cache used by backtests and ML training.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
        for symbol in symbols:
            symbol = symbol.upper()
            try:
                df = await self.provider.get_bars(symbol, "1Min", limit=lookback_bars)
            except Exception as exc:  # noqa: BLE001
                applog.error("data", f"{symbol}: warmup failed: {exc}")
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
        window_start = None if self.is_synthetic else datetime.now(UTC) - timedelta(minutes=150)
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
            tail = tail.iloc[-120:]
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
            df = df.iloc[:-1] if not df.empty else df  # drop the forming resampled bucket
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
        return age is not None and age > max_age_minutes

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
                    quotes[symbol] = Quote(symbol=symbol, price=round(price, 4), ts=ts)
        return quotes

    # ---- deep history (backtests / ML training) ----

    async def history(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        prefer_cache: bool = True,
    ) -> pd.DataFrame:
        """Range fetch with cache-first reads and automatic cache writes.

        Synthetic data is regenerated deterministically instead of cached.
        """
        symbol = symbol.upper()
        provider_key = self.provider.name
        if self.is_synthetic:
            return await self.provider.get_bars(symbol, timeframe, start=start, end=end)

        delta = timeframe_delta(timeframe)
        cached = self.cache.query(symbol, timeframe, start, end, provider=provider_key)

        if self.offline:
            # Research mode: cache-only. Serve the best local slice even when
            # the span is short -- callers handle short frames gracefully.
            if not cached.empty:
                span_ok = (
                    cached.index[0] <= pd.Timestamp(start) + delta * 3
                    and cached.index[-1] >= pd.Timestamp(end) - delta * 3
                )
                if span_ok:
                    return cached
                applog.debug("data", f"{symbol}: offline serving short slice ({len(cached)} bars)")
                return cached
            return cached

        if prefer_cache:
            if not cached.empty:
                span_ok = (
                    cached.index[0] <= pd.Timestamp(start) + delta * 3
                    and cached.index[-1] >= pd.Timestamp(end) - delta * 3
                )
                if span_ok:
                    return cached

        df = await self.provider.get_bars(symbol, timeframe, start=start, end=end)
        if df.empty:
            if not cached.empty:
                applog.warning("data", f"{symbol}: provider empty; serving {len(cached)} cached bars")
                return cached
            return df
        self.cache.upsert(symbol, timeframe, df, provider=provider_key)
        return df

    async def close(self) -> None:
        await self.provider.close()
        self.cache.close()
