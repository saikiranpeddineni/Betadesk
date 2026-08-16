import asyncio, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

async def main():
    from app.data.manager import make_provider, DataManager
    from app.config import Settings, DATA_DIR
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ET = ZoneInfo("America/New_York")
    start = datetime(2026, 8, 10, 9, 0, tzinfo=ET)
    end   = datetime(2026, 8, 10, 16, 0, tzinfo=ET)

    settings = Settings(mode="paper")
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data     = DataManager(provider, DATA_DIR / "bars_cache_test.db")

    df = await data.history("MU", "1Min", start, end)
    print(f"MU bars for Aug 10: {len(df)} rows")
    if not df.empty:
        print(df.head(3).to_string())
        print("...")
        print(df.tail(3).to_string())
    else:
        print("NO DATA RETURNED")

asyncio.run(main())
