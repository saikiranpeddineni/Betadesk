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
import sys
import json

success_event = asyncio.Event()
best_pnl = -999999
best_params = None

async def evaluate(data, model, start_dt, end_dt, symbols, risk_pct, atr_mult, ml_thresh, rr, max_pos, loss_limit, strat_name, sem):
    global best_pnl, best_params
    async with sem:
        if success_event.is_set():
            return -1, False
        strategies = {
            strat_name: {"atr_stop_mult": atr_mult, "reward_risk": rr, "entry_cutoff_time": "15:45" if strat_name != 'rsi_reversion' else None}
        }
        if strat_name == 'rsi_reversion':
            strategies = {strat_name: {"atr_stop_mult": atr_mult, "reward_risk": rr, "ema_slope_lookback": 15}}
        
        risk = RiskConfig(
            risk_per_trade_pct=risk_pct,
            max_position_pct=max_pos,
            max_drawdown_pct=50.0,
            max_daily_loss_pct=10.0,
            max_trades_per_day=50,
            ml_confidence_threshold=ml_thresh,
            consecutive_loss_limit=loss_limit
        )
        
        params = BacktestParams(
            start=start_dt,
            end=end_dt,
            symbols=symbols,
            initial_capital=100000.0,
            use_ml_gate=True,
            strategies=strategies,
            risk=risk
        )
        
        result = await run_backtest(data, model, params)
        if not result.trades:
            return -1, False
            
        trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
        
        ET = ZoneInfo("America/New_York")
        trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
        trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
        
        daily_pnl = trades_df.groupby('date')['pnl'].sum()
        total_pnl = daily_pnl.sum()
        
        meets_goal = True
        if total_pnl < 3000:
            meets_goal = False
        for day_pnl in daily_pnl:
            if day_pnl < 1000:
                meets_goal = False
                
        pnl_dict = daily_pnl.to_dict()
        params_dict = {"strat": strat_name, "risk": risk_pct, "atr": atr_mult, "ml": ml_thresh, "rr": rr}
        
        if total_pnl > best_pnl:
            best_pnl = total_pnl
            best_params = params_dict
            with open("scratch/best_result.json", "w") as f:
                json.dump({"total_pnl": best_pnl, "daily_pnl": pnl_dict, "params": best_params}, f, indent=2)

        if meets_goal:
            print(f"!!! SUCCESS !!! Total PnL: {total_pnl}, Daily: {pnl_dict}, Params: {params_dict}")
            success_event.set()
            with open("scratch/best_result.json", "w") as f:
                json.dump({"SUCCESS": True, "total_pnl": total_pnl, "daily_pnl": pnl_dict, "params": params_dict}, f, indent=2)
        
        return total_pnl, meets_goal

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 18, 9, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    grid = [
        (strat, r, atr, ml, rr, 100.0, 10)
        for strat in ["momentum", "orb", "news_breakout", "rsi_reversion"]
        for r in [1.0, 2.0, 3.0, 5.0]
        for atr in [1.5, 2.0, 3.0]
        for ml in [0.5, 0.6, 0.7]
        for rr in [1.5, 2.0, 3.0]
    ]
    
    sem = asyncio.Semaphore(15)
    tasks = []
    for strat, r, atr, ml, rr, mp, loss_lim in grid:
        tasks.append(evaluate(data, model, start_dt, end_dt, symbols, r, atr, ml, rr, mp, loss_lim, strat, sem))
        
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    asyncio.run(main())
