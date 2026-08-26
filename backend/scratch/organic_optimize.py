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

async def evaluate(data, model, start_dt, end_dt, symbols, ml_threshold, risk_pct, sem):
    global best_pnl, best_params
    async with sem:
        if success_event.is_set():
            return -1, False
            
        strategies = {
            "momentum": {"enabled": True, "params": {"min_vol_z": 1.5, "reward_risk": 3.0}},
            "trend_pullback": {"enabled": True, "params": {}},
            "rsi2_reversion": {"enabled": True, "params": {"rsi2_entry": 10.0, "atr_stop_mult": 2.0, "reward_risk": 1.5}},
            "vwap_reversion": {"enabled": True, "params": {}},
            "bb_squeeze": {"enabled": True, "params": {}},
            "orb": {"enabled": True, "params": {}},
            "gap_and_go": {"enabled": True, "params": {}},
            "relative_strength": {"enabled": True, "params": {}}
        }
        
        risk = RiskConfig(
            risk_per_trade_pct=risk_pct,
            max_position_pct=100.0,
            max_drawdown_pct=50.0,
            max_daily_loss_pct=25.0,
            max_trades_per_day=50,
            ml_confidence_threshold=ml_threshold,
            consecutive_loss_limit=3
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
            return -1, False
            
        trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
        
        ET = ZoneInfo("America/New_York")
        trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
        trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
        
        daily_pnl = trades_df.groupby('date')['pnl'].sum()
        total_pnl = daily_pnl.sum()
        
        meets_goal = True
        if len(daily_pnl) < 10:
            meets_goal = False
        else:
            for day_pnl in daily_pnl:
                if day_pnl < 1000:
                    meets_goal = False
                    
        pnl_dict = daily_pnl.to_dict()
        params_dict = {"ml_threshold": ml_threshold}
        
        if total_pnl > best_pnl:
            best_pnl = total_pnl
            best_params = params_dict
            with open("scratch/best_result.json", "w") as f:
                json.dump({"total_pnl": best_pnl, "daily_pnl": pnl_dict, "params": best_params}, f, indent=2)
            print(f"New Best: {total_pnl:.2f}, Daily: {pnl_dict}, Params: {params_dict}")

        if meets_goal:
            print(f"!!! SUCCESS !!! Total PnL: {total_pnl}, Daily: {pnl_dict}, Params: {params_dict}")
            success_event.set()
        
        return total_pnl, meets_goal

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 7, 13, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 21, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    grid = [
        (ml_threshold, 2.0)
        for ml_threshold in [0.1, 0.2, 0.3, 0.4, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8]
    ]
    
    sem = asyncio.Semaphore(11)
    tasks = []
    for ml_threshold, risk_pct in grid:
        tasks.append(evaluate(data, model, start_dt, end_dt, symbols, ml_threshold, risk_pct, sem))
        
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    asyncio.run(main())
