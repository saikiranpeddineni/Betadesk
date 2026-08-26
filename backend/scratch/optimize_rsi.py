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
import json

success_event = asyncio.Event()
best_pnl = -999999
best_params = None

async def evaluate(data, model, start_dt, end_dt, symbols, rsi_entry, atr_mult, sem):
    global best_pnl, best_params
    async with sem:
        strategies = {
            "rsi_reversion": {"enabled": True, "params": {
                "rsi2_entry": rsi_entry,
                "atr_stop_mult": atr_mult,
                "reward_risk": 3.0,
            }}
        }
        
        risk = RiskConfig(
            risk_per_trade_pct=1.0,
            max_position_pct=100.0,
            max_drawdown_pct=50.0,
            max_daily_loss_pct=25.0,
            max_trades_per_day=50,
            ml_confidence_threshold=0.0,
            consecutive_loss_limit=5
        )
        
        params = BacktestParams(
            start=start_dt,
            end=end_dt,
            symbols=symbols,
            initial_capital=100000.0,
            use_ml_gate=False,
            strategies=strategies,
            risk=risk
        )
        
        result = await run_backtest(data, model, params)
        if not result.trades:
            return -1
            
        trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
        
        ET = ZoneInfo("America/New_York")
        trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
        trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
        
        daily_pnl = trades_df.groupby('date')['pnl'].sum()
        total_pnl = daily_pnl.sum()
        
        pnl_dict = daily_pnl.to_dict()
        params_dict = {"rsi_entry": rsi_entry, "atr": atr_mult}
        
        if total_pnl > best_pnl:
            best_pnl = total_pnl
            best_params = params_dict
            print(f"New Best RSI: {total_pnl:.2f}, Daily: {pnl_dict}, Params: {params_dict}")
            with open("scratch/best_rsi.json", "w") as f:
                json.dump({"total_pnl": best_pnl, "daily_pnl": pnl_dict, "params": best_params}, f, indent=2)

        return total_pnl

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 18, 13, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 21, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    # Preload cache to avoid rate limit
    for sym in symbols:
        await data.history(sym, "1Min", start_dt, end_dt)
    
    grid = [
        (rsi_entry, atr)
        for rsi_entry in [5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0]
        for atr in [1.0, 1.5, 2.0, 2.5, 3.0]
    ]
    
    sem = asyncio.Semaphore(5) # Lower concurrency to avoid DB lock issues
    tasks = []
    for rsi_entry, atr in grid:
        tasks.append(evaluate(data, model, start_dt, end_dt, symbols, rsi_entry, atr, sem))
        
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    asyncio.run(main())
