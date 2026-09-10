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
import json

success_event = asyncio.Event()

async def evaluate(data, model, strat_name, rsi_min, rsi_max, vol_z, atr, rr, sem):
    async with sem:
        if success_event.is_set():
            return
            
        start_dt = datetime(2026, 8, 18, 9, 30, tzinfo=UTC)
        end_dt = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
        symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
        
        all_strats = list(REGISTRY.keys())
        strategies = {s: {"enabled": False} for s in all_strats}
        strategies[strat_name] = {
            "enabled": True, 
            "params": {
                "rsi_min": rsi_min,
                "rsi_max": rsi_max,
                "vol_z_min": vol_z,
                "atr_stop_mult": atr,
                "reward_risk": rr,
                "entry_cutoff_time": "15:45"
            }
        }
            
        risk = RiskConfig(
            risk_per_trade_pct=3.0,
            max_position_pct=100.0,
            max_drawdown_pct=50.0,
            max_daily_loss_pct=20.0,
            max_trades_per_day=50,
            ml_confidence_threshold=0.5,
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
            return
            
        trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
        ET = ZoneInfo("America/New_York")
        trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
        trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
        
        daily_pnl = trades_df.groupby('date')['pnl'].sum()
        total_pnl = daily_pnl.sum()
        
        meets_goal = True
        if total_pnl < 3000:
            meets_goal = False
        if len(daily_pnl) < 3:
            meets_goal = False
        for day_pnl in daily_pnl:
            if day_pnl < 1000:
                meets_goal = False
                
        if meets_goal:
            success_event.set()
            pnl_dict = daily_pnl.to_dict()
            params_dict = {"rsi_min": rsi_min, "rsi_max": rsi_max, "vol_z": vol_z, "atr": atr, "rr": rr}
            with open("scratch/deep_best.json", "w") as f:
                json.dump({"SUCCESS": True, "total_pnl": total_pnl, "daily_pnl": pnl_dict, "params": params_dict}, f, indent=2)

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    grid = [
        ("momentum", rsi_min, rsi_max, vol_z, atr, rr)
        for rsi_min in [30.0, 40.0, 50.0]
        for rsi_max in [70.0, 80.0, 90.0]
        for vol_z in [-1.0, 0.0, 1.0]
        for atr in [1.0, 2.0, 3.0]
        for rr in [1.0, 2.0, 3.0]
    ]
    
    sem = asyncio.Semaphore(15)
    tasks = []
    for strat, rsi_min, rsi_max, vol_z, atr, rr in grid:
        tasks.append(evaluate(data, model, strat, rsi_min, rsi_max, vol_z, atr, rr, sem))
        
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    asyncio.run(main())
