import asyncio
import os
import pandas as pd
from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.enums import DataFeed

ET = ZoneInfo("America/New_York")

async def analyze():
    # Make sure we use the paper api key if set, or just hardcode if we know it (bot uses env vars)
    api_key = os.environ.get("ALPACA_API_KEY", "")
    api_secret = os.environ.get("ALPACA_API_SECRET", "")
    
    if not api_key:
        from dotenv import load_dotenv
        load_dotenv()
        api_key = os.environ.get("ALPACA_API_KEY", "")
        api_secret = os.environ.get("ALPACA_API_SECRET", "")

    client = StockHistoricalDataClient(api_key, api_secret)
    
    symbols = ["MU", "NVDA", "QQQ", "SPY"]
    # Look at data from 09:30 ET to 10:30 ET
    start = datetime(2026, 8, 18, 9, 30, tzinfo=ET)
    end = datetime(2026, 8, 18, 10, 40, tzinfo=ET)
    
    req = StockBarsRequest(
        symbol_or_symbols=symbols,
        timeframe=TimeFrame.Minute,
        start=start,
        end=end,
        feed=DataFeed.IEX
    )
    
    print("Fetching minute data from Alpaca...")
    bars = client.get_stock_bars(req).df
    
    for symbol in symbols:
        print(f"\n{'='*40}")
        print(f"--- Analysis for {symbol} ---")
        if symbol not in bars.index:
            print("No data found.")
            continue
            
        df = bars.loc[symbol].copy()
        # convert timestamp to ET
        df.index = df.index.tz_convert(ET)
        
        # Calculate ORB high/low dynamically
        print(f"Time      | Open   | High   | Low    | Close  | Vol")
        print(f"{'-'*60}")
        
        or_high = -1
        or_low = float('inf')
        
        for ts, row in df.iterrows():
            t_str = ts.strftime('%H:%M:%S')
            minutes_passed = int((ts - start).total_seconds() / 60)
            
            # Update ORB dynamically up to 15 min (like the bot does)
            if minutes_passed <= 15:
                if row['high'] > or_high: or_high = row['high']
                if row['low'] < or_low: or_low = row['low']
                
            flag = ""
            if row['close'] < or_low and minutes_passed > 0:
                flag = f" <-- BREAKS OR LOW ({or_low:.2f})"
            elif row['close'] > or_high and minutes_passed > 0:
                flag = f" <-- BREAKS OR HIGH ({or_high:.2f})"
                
            # Filter output to relevant window
            if (ts.hour == 9 and ts.minute >= 50) or (ts.hour == 10 and ts.minute <= 10):
                print(f"{t_str} | {row['open']:6.2f} | {row['high']:6.2f} | {row['low']:6.2f} | {row['close']:6.2f} | {row['volume']:7.0f}{flag}")

if __name__ == "__main__":
    asyncio.run(analyze())
