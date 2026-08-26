import asyncio
import os
import pandas as pd
from datetime import datetime, UTC
from zoneinfo import ZoneInfo
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.enums import DataFeed
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.strategies.events import detect_event_and_facts

ET = ZoneInfo("America/New_York")

async def analyze():
    api_key = os.environ.get("ALPACA_API_KEY", "")
    api_secret = os.environ.get("ALPACA_API_SECRET", "")
    
    if not api_key:
        from dotenv import load_dotenv
        load_dotenv()
        api_key = os.environ.get("ALPACA_API_KEY", "")
        api_secret = os.environ.get("ALPACA_API_SECRET", "")

    client = StockHistoricalDataClient(api_key, api_secret)
    symbols = ["SPY", "QQQ", "NVDA", "MU"]
    start = datetime(2026, 8, 18, 9, 30, tzinfo=ET)
    end = datetime(2026, 8, 18, 10, 16, tzinfo=ET)
    
    req = StockBarsRequest(
        symbol_or_symbols=symbols,
        timeframe=TimeFrame.Minute,
        start=start,
        end=end,
        feed=DataFeed.IEX
    )
    
    print("Fetching minute data up to 10:16 ET...")
    bars = client.get_stock_bars(req).df
    
    for symbol in symbols:
        if symbol not in bars.index:
            continue
            
        df = bars.loc[symbol].copy()
        df.index = df.index.tz_convert(UTC) # Engine expects UTC index
        df.reset_index(inplace=True)
        df.rename(columns={"timestamp": "timestamp"}, inplace=True)
        df.set_index("timestamp", inplace=True)
        
        # Add mock required columns for events.py
        df['vwap'] = df['close']
        df['vol_z'] = 5.0
        df['atr14'] = df['close'] * 0.01
        
        event_type, facts = detect_event_and_facts(symbol, df)
        print(f"{symbol} at 10:16 ET:")
        print(f"  dist_orb: {facts.distance_from_orb_pct}")
        print(f"  event: {event_type}")

if __name__ == "__main__":
    asyncio.run(analyze())
