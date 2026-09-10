import asyncio
import pandas as pd
from datetime import datetime, UTC, timedelta
from pathlib import Path
from app.config import get_settings
from app.data.manager import DataManager, make_provider
from app.ai.model import SignalModel
from app.config import MODELS_DIR

from app.ai.features import compute_features

async def train():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 7, 13, 30, tzinfo=UTC)
    fetch_start = start_dt - timedelta(days=2)
    end_dt = datetime(2026, 8, 20, 21, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    frames = {}
    for sym in symbols:
        df = await data.history(sym, "1Min", fetch_start, end_dt)
        if not df.empty:
            df = compute_features(df)
            frames[sym] = df
            print(f"Loaded {len(df)} rows for {sym}")
            
    print("Training ML model...")
    info = model.train(frames, horizon_bars=60, threshold_pct=0.5)
    print("Training complete:")
    print(info)

if __name__ == "__main__":
    asyncio.run(train())
