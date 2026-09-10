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
import sys
import json

async def evaluate(data, model, strat_name, r, atr, ml, rr, loss_lim):
    start_dt = datetime(2026, 8, 18, 9, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    # disable all strategies except strat_name
    all_strats = list(REGISTRY.keys())
    strategies = {s: {"enabled": False} for s in all_strats}
    
    strategies[strat_name] = {"enabled": True, "params": {"atr_stop_mult": atr, "reward_risk": rr}}
    if strat_name == 'rsi2_reversion' or strat_name == 'rsi_reversion':
        strategies[strat_name]["params"]["ema_slope_lookback"] = 15
        
    risk = RiskConfig(
        risk_per_trade_pct=r,
        max_position_pct=100.0,
        max_drawdown_pct=50.0,
        max_daily_loss_pct=20.0,
        max_trades_per_day=50,
        ml_confidence_threshold=ml,
        consecutive_loss_limit=loss_lim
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
        return -1, False, None
        
    trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
    ET = ZoneInfo("America/New_York")
    trades_df['entry_at'] = pd.to_datetime(trades_df['entry_at']).dt.tz_convert(ET)
    trades_df['date'] = trades_df['entry_at'].dt.date.astype(str)
    
    daily_pnl = trades_df.groupby('date')['pnl'].sum()
    total_pnl = daily_pnl.sum()
    
    meets_goal = total_pnl >= 3000 and all(p >= 1000 for p in daily_pnl)
    return total_pnl, meets_goal, daily_pnl.to_dict()

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    print("Testing isolated combinations...", flush=True)
    grid = [
        ("momentum", 1.0, 1.5, 0.6, 2.0, 5),
        ("orb", 1.0, 1.5, 0.6, 2.0, 5),
        ("news_breakout", 1.0, 1.5, 0.6, 2.0, 5),
        ("rsi2_reversion", 1.0, 1.5, 0.6, 2.0, 5),
        ("vwap_reversion", 1.0, 1.5, 0.6, 2.0, 5),
        ("relative_strength", 1.0, 1.5, 0.6, 2.0, 5)
    ]
    
    for strat, r, atr, ml, rr, loss_lim in grid:
        try:
            tot, success, d_pnl = await evaluate(data, model, strat, r, atr, ml, rr, loss_lim)
            print(f"Total: {strat} = {tot}, Daily: {d_pnl}", flush=True)
            if success:
                print(f"!!! SUCCESS with {strat} !!!", flush=True)
        except Exception as e:
            print(f"Total: {strat} ERROR: {e}", flush=True)

if __name__ == "__main__":
    asyncio.run(main())
