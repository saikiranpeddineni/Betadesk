import asyncio
from datetime import date, datetime, timedelta, UTC
import pandas as pd
from app.config import get_settings
from app.data.manager import DataManager, make_provider
from app.strategies.events import detect_event_and_facts
from app.indicators.ta import enrich

async def main():
    settings = get_settings()
    provider = make_provider("synthetic", settings)
    from pathlib import Path
    data = DataManager(provider, Path("alphadesk.db"))
    
    start = datetime(2026, 8, 20, 9, 30, tzinfo=UTC)
    end = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    
    symbols = ["NVDA", "QQQ", "TSLA", "MU", "META", "SPY"]
    
    print("Checking events for today...")
    for sym in symbols:
        raw = await data.history(sym, "1Min", start, end)
        if raw.empty:
            print(f"{sym}: No data")
            continue
        
        df = enrich(raw)
        
        # Check every bar for expansion events
        expansions = 0
        for i in range(15, len(df)):
            sub_df = df.iloc[:i+1]
            event_type, facts = detect_event_and_facts(sym, sub_df)
            if event_type.value == "expansion" and facts.is_accepted:
                expansions += 1
                
        print(f"{sym}: Found {expansions} valid EXPANSION events")
        
if __name__ == "__main__":
    asyncio.run(main())
