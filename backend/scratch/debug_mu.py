import asyncio
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from app.config import get_settings
from app.data.loaders import get_historical_data
from app.indicators.ta import add_all_indicators
from app.strategies.news_breakout import NewsBreakout
from app.strategies.events import detect_event_and_facts
from app.strategies.base import StrategyContext

async def main():
    settings = get_settings()
    settings.mode = "paper"
    
    # Load data for MU
    df = await get_historical_data("MU", "2026-07-02", "2026-07-02", timeframe="1Min")
    if df.empty:
        print("Data is empty!")
        return
        
    df = add_all_indicators(df)
    
    strat = NewsBreakout({"atr_stop_mult": 2.0, "entry_cutoff_time": "15:45"})
    
    ET = ZoneInfo("America/New_York")
    for i in range(10, len(df)):
        bar_time = df.index[i].astimezone(ET)
        if bar_time.hour == 10 and bar_time.minute == 22:
            sub_df = df.iloc[:i+1]
            event, facts = detect_event_and_facts("MU", sub_df)
            print(f"Time: {bar_time.time()}")
            print(f"Event: {event}")
            print(f"Facts: {facts}")
            
            ctx = StrategyContext(
                position=None,
                event_type=event,
                facts=facts,
                mover_change_pct=0.0
            )
            signal = strat.on_bar(ctx, "MU", sub_df)
            print(f"Signal: {signal}")
            break

if __name__ == "__main__":
    asyncio.run(main())
