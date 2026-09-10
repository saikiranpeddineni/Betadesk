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

best_min_daily = -999999
best_params = None

async def evaluate(data, model, start_dt, end_dt, symbols, orb_rr, mom_rr, rsi_rr, atr_mult, sem):
    global best_min_daily, best_params
    async with sem:
        strategies = {
            "orb": {"enabled": True, "params": {"reward_risk": orb_rr, "atr_stop_mult": atr_mult}},
            "momentum": {"enabled": True, "params": {"reward_risk": mom_rr, "atr_stop_mult": atr_mult}},
            "rsi_reversion": {"enabled": True, "params": {"reward_risk": rsi_rr, "atr_stop_mult": atr_mult}},
            "vwap_reversion": {"enabled": True},
            "news_breakout": {"enabled": True}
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
            initial_capital=100_000.0,
            use_ml_gate=True,
            disable_scanner=False,
            strategies=strategies,
            risk=risk
        )
        
        result = await run_backtest(data, model, params)
        if not result.trades: return
            
        trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
        ET = ZoneInfo("America/New_York")
        trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
        trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
        
        daily_pnl = trades_df.groupby('date')['pnl'].sum()
        min_daily = daily_pnl.min()
        
        params_dict = {"orb_rr": orb_rr, "mom_rr": mom_rr, "rsi_rr": rsi_rr, "atr": atr_mult}
        
        if len(daily_pnl) >= 7 and min_daily > best_min_daily:
            best_min_daily = min_daily
            best_params = params_dict
            print(f"New Best Min Daily: {min_daily:.2f}, Params: {params_dict}, Total: {daily_pnl.sum():.2f}")

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 11, 13, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 21, 21, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    grid = [
        (orb_rr, mom_rr, rsi_rr, atr)
        for orb_rr in [3.0, 4.0, 5.0]
        for mom_rr in [3.0, 4.0, 5.0]
        for rsi_rr in [2.0, 3.0, 4.0]
        for atr in [1.0, 1.5, 2.0]
    ]
    
    sem = asyncio.Semaphore(10)
    tasks = []
    for orb_rr, mom_rr, rsi_rr, atr in grid:
        tasks.append(evaluate(data, model, start_dt, end_dt, symbols, orb_rr, mom_rr, rsi_rr, atr, sem))
        
    await asyncio.gather(*tasks)

if __name__ == "__main__":
    asyncio.run(main())
