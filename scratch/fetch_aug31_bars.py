import asyncio
import sys
import os
import sqlite3
import pandas as pd
from datetime import datetime, UTC
from zoneinfo import ZoneInfo

sys.path.insert(0, "backend")

from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider

ET = ZoneInfo("America/New_York")

async def fetch_bars_for_forensics():
    settings = get_settings()
    provider = AlpacaDataProvider(settings.alpaca_api_key, settings.alpaca_api_secret)
    
    con_alpha = sqlite3.connect("data/alphadesk.db")
    trades_raw = con_alpha.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at >= '2026-08-31' ORDER BY exit_at").fetchall()
    
    symbols = list(set([r[2] for r in trades_raw]))
    print(f"Fetching 1-min bars for {len(symbols)} symbols on 2026-08-31 via Alpaca...")
    
    start_dt = datetime(2026, 8, 31, 13, 0, tzinfo=UTC)
    end_dt = datetime(2026, 8, 31, 20, 30, tzinfo=UTC)
    
    bars_dict = {}
    for sym in symbols:
        try:
            df = await provider.fetch_history(sym, "1Min", start_dt, end_dt)
            if df is not None and not df.empty:
                bars_dict[sym] = df
                print(f"  {sym:<6}: {len(df)} bars fetched (Low: ${df['low'].min():.2f}, High: ${df['high'].max():.2f}, EOD: ${df['close'].iloc[-1]:.2f})")
            else:
                print(f"  {sym:<6}: 0 bars returned")
        except Exception as e:
            print(f"  {sym:<6}: Error fetching: {e}")
            
    await provider.close()
    return bars_dict

if __name__ == "__main__":
    asyncio.run(fetch_bars_for_forensics())
