"""Alpaca market data provider (alpaca-py SDK).

Feed selection (ALPACA_DATA_FEED):
- "iex" (default): free plan, IEX exchange only. Volume is a fraction of
  consolidated tape, so RVOL/liquidity reads are understated and spreads
  look wider than the NBBO. Safe default: never hard-fails on free plans.
- "sip": consolidated tape (all exchanges). Requires a paid Algo Trader
  Plus subscription; if the account lacks it, requests fail and this
  provider logs loudly and falls back to IEX once (feed downgrade), rather
  than silently returning no data.

Requires ALPACA_API_KEY / ALPACA_API_SECRET.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pandas as pd

from app.core.domain import Quote
from app.core.logging import applog
from app.data.base import DataProvider, empty_bars, normalize_bars

_TF_MAP = {"1Min": ("Minute", 1), "5Min": ("Minute", 5), "15Min": ("Minute", 15), "1Day": ("Day", 1)}


class AlpacaDataProvider(DataProvider):
    name = "alpaca"

    def __init__(self, api_key: str, api_secret: str, feed: str = "iex") -> None:
        feed = str(feed or "iex").lower()
        if feed not in ("iex", "sip"):
            raise ValueError(f"alpaca data feed must be 'iex' or 'sip', got {feed!r}")
        self.feed = feed
        self._feed_downgraded = False
        if not (api_key and api_secret):
            raise RuntimeError("Alpaca data provider requires ALPACA_API_KEY and ALPACA_API_SECRET")
        try:
            from alpaca.data.historical import StockHistoricalDataClient
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("alpaca-py is not installed; run the install script") from exc
        self._client = StockHistoricalDataClient(api_key, api_secret)

    def _data_feed(self):  # noqa: ANN202
        from alpaca.data.enums import DataFeed
        return DataFeed.SIP if self.feed == "sip" else DataFeed.IEX

    def _maybe_downgrade_feed(self, exc: Exception) -> bool:
        """SIP subscription errors -> one-way downgrade to IEX with loud log."""
        if self.feed == "sip" and not self._feed_downgraded:
            text = str(exc).lower()
            if any(k in text for k in ("subscription", "sip", "403", "not authorized",
                                       "permission")):
                self.feed = "iex"
                self._feed_downgraded = True
                applog.error("data.alpaca",
                             f"SIP feed unavailable ({exc}); downgraded to IEX. "
                             f"Set ALPACA_DATA_FEED=iex or upgrade the data plan.")
                return True
        return False

    def _fetch_bars(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        unit_name, amount = _TF_MAP[timeframe]
        tf = TimeFrame(amount, TimeFrameUnit.Minute if unit_name == "Minute" else TimeFrameUnit.Day)
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=tf,
            start=start,
            end=end,
            feed=self._data_feed()
        )
        result = self._client.get_stock_bars(req)
        df = result.df
        if df is None or df.empty:
            return empty_bars()
        if isinstance(df.index, pd.MultiIndex):
            df = df.xs(symbol, level="symbol")
        return normalize_bars(df[["open", "high", "low", "close", "volume"]])

    async def get_bars_multi(
        self,
        symbols: list[str],
        timeframe: str = "1Min",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, pd.DataFrame]:
        """ONE rate-limited request for every symbol's bars (alpaca-py native batching)."""
        if not symbols:
            return {}
        if timeframe not in _TF_MAP:
            raise ValueError(f"Unsupported timeframe {timeframe!r}")
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        end = end or datetime.now(UTC)
        unit_name, amount = _TF_MAP[timeframe]
        tf = TimeFrame(amount, TimeFrameUnit.Minute if unit_name == "Minute" else TimeFrameUnit.Day)

        def fetch() -> dict[str, pd.DataFrame]:
            # Build request per attempt so a SIP->IEX downgrade takes effect.
            req = StockBarsRequest(
                symbol_or_symbols=[s.upper() for s in symbols],
                timeframe=tf, start=start, end=end, feed=self._data_feed(),
            )
            result = self._client.get_stock_bars(req)
            df = result.df
            out: dict[str, pd.DataFrame] = {}
            if df is None or df.empty:
                return {s.upper(): empty_bars() for s in symbols}
            if isinstance(df.index, pd.MultiIndex):
                for sym in symbols:
                    key = sym.upper()
                    sub = df.xs(key, level="symbol") if key in df.index.get_level_values("symbol") else None
                    out[key] = normalize_bars(sub[["open", "high", "low", "close", "volume"]]) if sub is not None and not sub.empty else empty_bars()
                return out
            # single-symbol response shape
            key = symbols[0].upper()
            out[key] = normalize_bars(df[["open", "high", "low", "close", "volume"]])
            return out

        for attempt in range(3):
            try:
                return await asyncio.to_thread(fetch)
            except Exception as exc:  # noqa: BLE001
                if self._maybe_downgrade_feed(exc):
                    continue  # immediate retry on IEX, like get_bars
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                applog.error("data.alpaca", f"batch bars failed for {len(symbols)} symbols: {exc}")
                return {}

    async def get_bars(
        self,
        symbol: str,
        timeframe: str = "1Min",
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        if timeframe not in _TF_MAP:
            raise ValueError(f"Unsupported timeframe {timeframe!r}")
        end = end or datetime.now(UTC)
        if start is None:
            days = 5 if timeframe != "1Day" else 365
            start = end - timedelta(days=days)
        try:
            df = await asyncio.to_thread(self._fetch_bars, symbol.upper(), timeframe, start, end)
        except Exception as exc:  # noqa: BLE001
            if self._maybe_downgrade_feed(exc):
                try:
                    df = await asyncio.to_thread(self._fetch_bars, symbol.upper(), timeframe, start, end)
                except Exception as exc2:  # noqa: BLE001
                    applog.error("data.alpaca", f"{symbol}: bars failed after feed downgrade: {exc2}")
                    return empty_bars()
            else:
                applog.error("data.alpaca", f"{symbol}: bars failed: {exc}")
                return empty_bars()
        if limit:
            df = df.iloc[-limit:]
        return df

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        def fetch() -> dict[str, Quote]:
            from alpaca.data.requests import StockSnapshotRequest
    
            snapshots = self._client.get_stock_snapshot(
                StockSnapshotRequest(symbol_or_symbols=list(symbols), feed=self._data_feed())
            )
            quotes: dict[str, Quote] = {}
            for symbol, snap in snapshots.items():
                try:
                    trade = snap.latest_trade
                    daily = snap.daily_bar
                    prev = snap.previous_daily_bar
                    if trade is None or not trade.price or float(trade.price) <= 0:
                        continue
                    price = float(trade.price)
                    lq = getattr(snap, "latest_quote", None)
                    bid = float(lq.bid_price) if lq is not None and getattr(lq, "bid_price", None) else None
                    ask = float(lq.ask_price) if lq is not None and getattr(lq, "ask_price", None) else None
                    if bid is not None and bid <= 0:
                        bid = None
                    if ask is not None and (ask <= 0 or (bid is not None and ask < bid)):
                        ask = None
                    prev_close = float(prev.close) if prev else price
                    quotes[symbol.upper()] = Quote(
                        symbol=symbol.upper(),
                        price=round(price, 2),
                        change_pct=round((price / prev_close - 1.0) * 100.0, 3) if prev_close else 0.0,
                        volume=float(daily.volume) if daily else 0.0,
                        bid=bid, ask=ask,
                        ts=trade.timestamp if trade.timestamp.tzinfo else trade.timestamp.replace(tzinfo=UTC),
                    )
                except Exception as exc:  # noqa: BLE001
                    applog.warning("data.alpaca", f"{symbol}: snapshot parse failed: {exc}")
            return quotes

        try:
            return await asyncio.to_thread(fetch)
        except Exception as exc:  # noqa: BLE001
            if self._maybe_downgrade_feed(exc):
                try:
                    return await asyncio.to_thread(fetch)
                except Exception as exc2:  # noqa: BLE001
                    applog.error("data.alpaca", f"snapshot batch failed after downgrade: {exc2}")
                    return {}
            applog.error("data.alpaca", f"snapshot batch failed: {exc}")
            return {}
