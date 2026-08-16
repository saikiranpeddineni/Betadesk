import asyncio, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

async def main():
    from app.data.manager import make_provider, DataManager
    from app.config import Settings, DATA_DIR
    from app.ai.features import compute_features
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import pandas as pd

    ET = ZoneInfo("America/New_York")
    start = datetime(2026, 8, 10, 9, 0, tzinfo=ET)
    end   = datetime(2026, 8, 10, 16, 0, tzinfo=ET)

    settings = Settings(mode="paper")
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data     = DataManager(provider, DATA_DIR / "bars_cache_test.db")

    df_raw = await data.history("MU", "1Min", start, end)
    df = compute_features(df_raw)
    
    df_et = df.copy()
    df_et.index = df_et.index.tz_convert(ET)
    
    # Show bars around 09:43 ET
    mask = (df_et.index.hour == 9) & (df_et.index.minute >= 30) & (df_et.index.minute <= 50)
    sub = df_et.loc[mask, ["open","high","low","close","volume","vwap","vwap_dist_pct","rsi2","atr14","er20"]].head(20)
    print("=== 9:30-9:50 ET bars with features ===")
    print(sub.to_string())
    
    # Check z-scores
    from app.indicators.ta import rolling_zscore
    z = rolling_zscore(df["vwap_dist_pct"], 60)
    z.index = z.index.tz_convert(ET)
    print("\n=== z-scores for first 30 market bars ===")
    print(z[mask].head(20))

asyncio.run(main())
