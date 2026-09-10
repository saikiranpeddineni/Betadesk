import asyncio
import sys
from datetime import datetime, time
from zoneinfo import ZoneInfo
import pandas as pd

sys.path.insert(0, "backend")
from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider
from app.indicators import classify_regime

ET = ZoneInfo("America/New_York")
settings = get_settings()
provider = AlpacaDataProvider(api_key=settings.alpaca_api_key, api_secret=settings.alpaca_api_secret)

async def check_regimes():
    days = ["2026-08-27", "2026-08-31", "2026-09-01", "2026-09-02", "2026-09-03"]
    for d_str in days:
        dt_day = datetime.strptime(d_str, "%Y-%m-%d").date()
        start = datetime.combine(dt_day, time(9, 30), tzinfo=ET)
        end = datetime.combine(dt_day, time(16, 0), tzinfo=ET)
        
        df_spy = await provider.get_bars("SPY", "1Min", start=start, end=end)
        if df_spy is not None and not df_spy.empty:
            # check regime at 10:00 AM, 11:00 AM, 12:00 PM, 14:00 PM
            r10 = classify_regime(df_spy[df_spy.index <= datetime.combine(dt_day, time(10, 0), tzinfo=ET)])
            r11 = classify_regime(df_spy[df_spy.index <= datetime.combine(dt_day, time(11, 0), tzinfo=ET)])
            r12 = classify_regime(df_spy[df_spy.index <= datetime.combine(dt_day, time(12, 0), tzinfo=ET)])
            print(f"{d_str}: 10:00={r10.value:<10} 11:00={r11.value:<10} 12:00={r12.value:<10}")

asyncio.run(check_regimes())
