import sys
sys.path.insert(0, 'backend')
import asyncio
import sqlite3
from datetime import datetime, timedelta, UTC
from app.config import get_settings
from app.data.manager import make_provider
from app.data.store import BarCache
from pathlib import Path

# All tickers from trades in alphadesk.db
con = sqlite3.connect('data/alphadesk.db')
rows = con.cursor().execute("SELECT DISTINCT symbol FROM trades WHERE exit_at IS NOT NULL").fetchall()
trade_tickers = sorted([r[0].upper() for r in rows if r[0]])
print(f"Total trade tickers to ensure: {len(trade_tickers)}")

cache = BarCache(Path("data/bars_cache.db"))
con_cache = sqlite3.connect('data/bars_cache.db')
cached_syms = set([r[0] for r in con_cache.cursor().execute("SELECT DISTINCT symbol FROM bars WHERE tf = '1Min'").fetchall()])

missing_or_needed = trade_tickers
print(f"Checking bar data for all {len(missing_or_needed)} trade tickers...")

async def main():
    s = get_settings()
    provider = make_provider('alpaca', s)
    end = datetime.now(UTC)
    start = end - timedelta(days=20) # 20 days covers all 10 sessions back to Aug 21
    
    # Fetch in batches of 15 symbols
    batch_size = 15
    for i in range(0, len(missing_or_needed), batch_size):
        batch = missing_or_needed[i:i+batch_size]
        print(f"Fetching batch {i//batch_size + 1}/{(len(missing_or_needed)-1)//batch_size + 1}: {batch}", flush=True)
        try:
            bars_dict = await provider.get_bars_multi(batch, "1Min", start, end)
            for sym, df in bars_dict.items():
                if not df.empty:
                    cnt = cache.upsert(sym, "1Min", df, provider="alpaca")
                    print(f"  Cached {sym}: {cnt} bars", flush=True)
                else:
                    print(f"  {sym}: 0 bars returned", flush=True)
        except Exception as e:
            print(f"  Error on batch {batch}: {e}", flush=True)

asyncio.run(main())
print("Finished syncing trade tickers into data/bars_cache.db", flush=True)

