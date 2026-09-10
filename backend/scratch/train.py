import asyncio
import pandas as pd
from pathlib import Path
from app.config import get_settings, MODELS_DIR
from app.data.manager import DataManager, make_provider
from app.ai.model import SignalModel
from datetime import datetime, UTC

async def train():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    start_dt = datetime(2026, 6, 1, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, tzinfo=UTC)
    
    frames = {}
    for sym in symbols:
        df = await data.history(sym, '1Min', start_dt, end_dt)
        if not df.empty:
            frames[sym] = df
            
    model = SignalModel(MODELS_DIR)
    # Train model to predict a 0.2% move over the next 15 bars
    info = model.train(frames, horizon_bars=15, threshold_pct=0.20)
    print(info)

if __name__ == "__main__":
    asyncio.run(train())
