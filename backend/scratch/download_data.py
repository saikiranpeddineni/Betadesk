import asyncio
from datetime import datetime, UTC
from pathlib import Path
from app.config import get_settings
from app.data.manager import DataManager, make_provider

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    
    start_dt = datetime(2026, 8, 18, 9, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    print("Downloading data...")
    for sym in symbols:
        print(f"Fetching {sym}...")
        df = await data.history(sym, "1Min", start_dt, end_dt, prefer_cache=False)
        print(f"  {sym}: {len(df)} rows.")
        
    await data.close()

if __name__ == "__main__":
    asyncio.run(main())
