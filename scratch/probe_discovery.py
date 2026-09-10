"""Probe: can we discover movers across the WHOLE Alpaca universe for free?

1. Count tradable US equities via assets API (needs TradingClient).
2. Test chunked snapshot quotes (data client) incl. yesterday's penny movers.
"""
import asyncio
import os
import sys
import time
from datetime import datetime, UTC
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from dotenv import load_dotenv

load_dotenv()

KEY = os.environ["ALPACA_API_KEY"]
SEC = os.environ["ALPACA_API_SECRET"]


def probe():
    from alpaca.trading.client import TradingClient
    from alpaca.trading.requests import GetAssetsRequest
    from alpaca.trading.enums import AssetStatus, AssetClass
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockSnapshotRequest
    from alpaca.data.enums import DataFeed

    tc = TradingClient(KEY, SEC, paper=True)
    assets = tc.get_all_assets(GetAssetsRequest(
        status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
    tradable = [a for a in assets if a.tradable and a.shortable]
    print(f"[assets] total US equity={len(assets)}  tradable+shortable={len(tradable)}")

    dc = StockHistoricalDataClient(KEY, SEC)
    # chunked snapshot incl. yesterday's movers + some dust
    chunk = ["DAIC", "GIPR", "XPON", "LUCY", "FLZH", "TRUG", "SDST", "AAPL", "MU"]
    t0 = time.time()
    snap = dc.get_stock_snapshot(StockSnapshotRequest(
        symbol_or_symbols=chunk, feed=DataFeed.IEX))
    dt = time.time() - t0
    print(f"[snapshot] {len(chunk)} syms in {dt:.2f}s")
    for s in chunk:
        q = snap.get(s) if hasattr(snap, "get") else getattr(snap, s, None)
        if not q or q.latest_trade is None:
            print(f"  {s}: NO QUOTE")
            continue
        px = float(q.latest_trade.price)
        pc = float(q.previous_daily_bar.close) if q.previous_daily_bar else float("nan")
        ts = q.latest_trade.timestamp
        stale = (datetime.now(UTC) - (ts if ts.tzinfo else ts.replace(tzinfo=UTC))).total_seconds()
        print(f"  {s:5s} px={px:9.3f} prev_close={pc:9.3f} chg={((px/pc)-1)*100:+7.2f}% "
              f"age={stale:6.0f}s")

    # timing test: 300-symbol chunk
    syms = [a.symbol for a in tradable[:300]]
    t0 = time.time()
    snap2 = dc.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=syms, feed=DataFeed.IEX))
    n_ok = sum(1 for s in syms if (snap2.get(s) if hasattr(snap2, "get") else None) is not None
               and snap2.get(s).latest_trade)
    print(f"[snapshot] {len(syms)}-symbol chunk: {time.time()-t0:.2f}s, {n_ok} quoted")
    print(f"=> full universe ~= {len(tradable)/300*1:.0f} chunks; est {(len(tradable)/300)*(time.time()-t0):.0f}s per full scan")


probe()
