import asyncio
import pandas as pd
from datetime import datetime, UTC
from pathlib import Path
from app.config import get_settings, RiskConfig
from app.backtest.engine import run_backtest, BacktestParams
from app.data.manager import DataManager, make_provider
from app.ai.model import SignalModel
from app.config import MODELS_DIR
from zoneinfo import ZoneInfo
from app.strategies.base import REGISTRY

async def evaluate():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 18, 9, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    all_strats = list(REGISTRY.keys())
    strategies = {s: {"enabled": False} for s in all_strats}
    strategies["momentum"] = {"enabled": True, "params": {"atr_stop_mult": 2.0, "reward_risk": 2.0}}
    
    risk = RiskConfig(
        risk_per_trade_pct=3.0,
        max_position_pct=100.0,
        max_drawdown_pct=50.0,
        max_daily_loss_pct=20.0,
        max_trades_per_day=50,
        ml_confidence_threshold=0.0,
        consecutive_loss_limit=5
    )
    
    params = BacktestParams(
        start=start_dt,
        end=end_dt,
        symbols=symbols,
        initial_capital=100000.0,
        use_ml_gate=True,
        disable_scanner=True,
        strategies=strategies,
        risk=risk
    )
    
    result = await run_backtest(data, model, params)
    
    if not result.trades:
        print("No trades found.")
        return
        
    trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
    ET = ZoneInfo("America/New_York")
    trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
    trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
    
    daily_pnl = trades_df.groupby('date')['pnl'].sum()
    print("Daily PNL:")
    print(daily_pnl)
    print(f"Total: {daily_pnl.sum()}")

if __name__ == "__main__":
    asyncio.run(evaluate())
