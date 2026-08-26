"""Probe 3: inspect volume/close around open for AAPL & BMNR, Aug 24 vs 25."""
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

ET = ZoneInfo("America/New_York")


async def main():
    from app.ai.features import compute_features
    from app.config import DATA_DIR, Settings
    from app.data.manager import DataManager, make_provider

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")

    start = datetime.fromisoformat("2026-08-20T00:00:00+00:00")
    end = datetime.fromisoformat("2026-08-26T00:00:00+00:00")

    for sym in ("AAPL", "BMNR"):
        raw = await data.history(sym, "1Min", start, end)
        df = compute_features(raw)
        print(f"\n=== {sym} cols={list(df.columns)}")
        for day in ("2026-08-22", "2026-08-23", "2026-08-24", "2026-08-25"):
            d = df[df.index.tz_convert(ET).date == datetime.fromisoformat(day).date()]
            if len(d) == 0:
                print(f"{day}: no bars")
                continue
            rth = d.between_time("09:30", "09:45")
            pre = d[d.index.tz_convert(ET).time < __import__("datetime").time(9, 30)]
            print(f"{day}: bars={len(d)} prem={len(pre)} | RTH vol mean={rth['volume'].mean():,.0f} "
                  f"prem vol mean={pre['volume'].mean() if len(pre) else 0:,.0f}")
        # show exact window the risk manager would see at 09:36 Aug 25
        cut = pd_ts = None
        import pandas as pd
        cut = pd.Timestamp("2026-08-25 13:36:00", tz="UTC")
        win = df[df.index <= cut].tail(10)
        print(win[["close", "volume"]].to_string())


asyncio.run(main())
