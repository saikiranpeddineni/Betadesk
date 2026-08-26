import asyncio, pandas as pd, json
from datetime import datetime, UTC
from pathlib import Path
from app.config import get_settings
from app.data.manager import DataManager, make_provider

async def find_trades():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    symbols = ["AAPL", "MSFT", "NVDA", "TSLA", "AMD", "META"]
    days = ["2026-08-12", "2026-08-13", "2026-08-14", "2026-08-17", "2026-08-18", "2026-08-19", "2026-08-20"]
    
    for day in days:
        print(f"\n--- {day} ---")
        for sym in symbols:
            try:
                df = await data.provider.get_bars(sym, "1Min", limit=2000)
                df["date"] = df.index.tz_convert("America/New_York").date.astype(str)
                df_day = df[df["date"] == day]
                if df_day.empty: continue
                max_row = df_day.loc[df_day["high"].idxmax()]
                min_row = df_day.loc[df_day["low"].idxmin()]
                diff = max_row["high"] - min_row["low"]
                pct = diff / min_row["low"] * 100
                if pct > 3.0:
                    print(f'{sym}: {pct:.1f}% move from {min_row.name.strftime("%H:%M")} to {max_row.name.strftime("%H:%M")}')
            except Exception as e:
                pass

asyncio.run(find_trades())
