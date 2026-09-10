import asyncio
from datetime import date, datetime, timedelta, UTC
import pandas as pd
from app.config import get_settings
from app.data.manager import DataManager, make_provider
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.base import StrategyContext
from app.core.domain import Regime
from app.strategies.events import detect_event_and_facts
from app.indicators.ta import enrich

async def main():
    settings = get_settings()
    provider = make_provider("synthetic", settings)
    from pathlib import Path
    data = DataManager(provider, Path("alphadesk.db"))
    
    start = datetime(2026, 8, 20, 9, 30, tzinfo=UTC)
    end = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    
    symbols = ["NVDA", "TSLA"]
    strat = OpeningRangeBreakout()
    
    for sym in symbols:
        strat.reset()
        raw = await data.history(sym, "1Min", start, end)
        if raw.empty:
            continue
        
        df = enrich(raw)
        
        for i in range(15, len(df)):
            sub_df = df.iloc[:i+1]
            now_dt = sub_df.index[-1]
            event_type, facts = detect_event_and_facts(sym, sub_df)
            
            ctx = StrategyContext(
                position=None,
                equity=100_000,
                regime=Regime.TREND_UP,
                now=now_dt.to_pydatetime(),
                event_type=event_type,
                facts=facts
            )
            
            sig = strat.on_bar(ctx, sym, sub_df)
            if sig:
                print(f"{sym} at {now_dt}: {sig.action} - {sig.reason}")
        
if __name__ == "__main__":
    asyncio.run(main())
