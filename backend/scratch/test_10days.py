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
import app.strategies.momentum
import app.strategies.rsi_reversion
import json

async def evaluate():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 12, 13, 30, tzinfo=UTC) # 9:30 ET
    end_dt = datetime(2026, 8, 20, 21, 0, tzinfo=UTC) # 17:00 ET
    symbols = ["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"]
    
    all_strats = list(REGISTRY.keys())
    strategies = None # Use DB strategies
    _ = {
        "momentum": {"enabled": True, "params": {"min_vol_z": 1.5, "reward_risk": 4.0}},
        "trend_pullback": {"enabled": True, "params": {}},
        "rsi2_reversion": {"enabled": True, "params": {"rsi2_entry": 10.0, "atr_stop_mult": 1.0, "reward_risk": 2.5}},
        "vwap_reversion": {"enabled": True, "params": {}},
        "bb_squeeze": {"enabled": True, "params": {}},
        "orb": {"enabled": True, "params": {"atr_stop_mult": 1.5, "reward_risk": 3.0}},
        "gap_and_go": {"enabled": True, "params": {}},
        "relative_strength": {"enabled": True, "params": {}}
    }
    
    risk = None # Use DB risk config
    _ = RiskConfig(
        risk_per_trade_pct=1.0,
        max_position_pct=100.0,
        max_drawdown_pct=50.0,
        max_daily_loss_pct=25.0,
        max_trades_per_day=50,
        ml_confidence_threshold=0.65,
        consecutive_loss_limit=5
    )
    
    params = BacktestParams(
        start=start_dt,
        end=end_dt,
        symbols=symbols,
        starting_cash=100000.0,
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
    
    pnl_dict = daily_pnl.to_dict()
    total_pnl = daily_pnl.sum()
    with open("scratch/best_result.json", "w") as f:
        json.dump({"SUCCESS": True, "total_pnl": total_pnl, "daily_pnl": pnl_dict, "params": {"strategy": "hindsight"}}, f, indent=2)
        
    trades_df.to_csv("scratch/trades_dump.csv", index=False)

if __name__ == "__main__":
    asyncio.run(evaluate())
