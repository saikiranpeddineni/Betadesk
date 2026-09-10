"""Diagnose discovery funnel: where do candidates die?"""
import asyncio
import os
import sys
from datetime import datetime, UTC
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
os.environ["BOT_FULL_DISCOVERY"] = "1"
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetAssetsRequest
from alpaca.trading.enums import AssetStatus, AssetClass
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockSnapshotRequest
from alpaca.data.enums import DataFeed

KEY = os.environ["ALPACA_API_KEY"]; SEC = os.environ["ALPACA_API_SECRET"]

tc = TradingClient(KEY, SEC, paper=True)
assets = tc.get_all_assets(GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
syms = sorted(a.symbol for a in assets if a.tradable and a.shortable)
print(f"universe={len(syms)}")

dc = StockHistoricalDataClient(KEY, SEC)
snaps = {}
for i in range(0, len(syms), 300):
    chunk = syms[i:i+300]
    try:
        s = dc.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=chunk, feed=DataFeed.IEX))
        snaps.update({k: v for k, v in s.items() if v is not None})
    except Exception as e:
        print(f"chunk {i}: FAIL {str(e)[:80]}")
print(f"snapshot objects={len(snaps)}")

have_trade = {k: v for k, v in snaps.items() if v.latest_trade is not None}
print(f"with latest_trade={len(have_trade)}")
now = datetime.now(UTC)
ages = []
fresh = {}
for k, v in have_trade.items():
    ts = v.latest_trade.timestamp
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    age = (now - ts).total_seconds()
    ages.append(age)
    if age <= 300:
        fresh[k] = (age, v)
ages.sort()
print(f"age pcts: min={ages[0]:.0f}s p10={ages[len(ages)//10]:.0f}s p50={ages[len(ages)//2]:.0f}s p90={ages[-len(ages)//10]:.0f}s max={ages[-1]:.0f}s")
print(f"fresh<=300s: {len(fresh)}")

movers = []
for k, (age, v) in fresh.items():
    if v.previous_daily_bar is None: continue
    pc = float(v.previous_daily_bar.close); px = float(v.latest_trade.price)
    if pc < 0.10 or px <= 0: continue
    chg = (px / pc - 1) * 100
    if abs(chg) >= 0.5:
        movers.append((k, chg, px))
movers.sort(key=lambda x: x[1])
print(f"movers>=0.5%: {len(movers)}")
print("top losers:", [(s, f"{c:+.1f}%") for s, c, p in movers[:10]])
print("top gainers:", [(s, f"{c:+.1f}%") for s, c, p in movers[-10:]])
