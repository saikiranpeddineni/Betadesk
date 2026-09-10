import asyncio
import pandas as pd
from datetime import datetime, UTC
from zoneinfo import ZoneInfo
from app.config import get_settings
from app.backtest.engine import run_backtest, BacktestParams
from app.backtest.engine import run_backtest
from app.data.manager import DataManager, make_provider
from app.ai.model import SignalModel
from pathlib import Path

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    from app.config import MODELS_DIR
    model = SignalModel(MODELS_DIR)
    
    start_dt = datetime(2026, 8, 18, 9, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 20, 16, 0, tzinfo=UTC)
    
    params = BacktestParams(
        start=start_dt,
        end=end_dt,
        symbols=["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"],
        initial_capital=100000.0,
        risk_per_trade_pct=0.5, # Assuming standard risk
        use_ml_gate=True # Enable ML gate to filter low probability setups
    )
    
    print(f"Running backtest from {params.start} to {params.end}...")
    result = await run_backtest(data, model, params)
    
    if result.trades:
        trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
        print(f"\nTotal Trades: {len(trades_df)}")
        print(f"Win Rate: {(trades_df['pnl'] > 0).mean() * 100:.1f}%")
        print(f"Total PnL: ${trades_df['pnl'].sum():.2f}")
        
        print("\nTop 5 Winners:")
        print(trades_df.sort_values("pnl", ascending=False).head(5)[["symbol", "strategy", "side", "pnl", "exit_reason"]])
        
        print("\nTop 5 Losers:")
        print(trades_df.sort_values("pnl", ascending=True).head(5)[["symbol", "strategy", "side", "pnl", "exit_reason"]])
        
        print("\nAAPL Trades:")
        print(trades_df[trades_df['symbol'] == 'AAPL'][["entry_at", "exit_at", "strategy", "side", "pnl", "exit_reason"]])
    else:
        print("No trades taken.")

if __name__ == "__main__":
    asyncio.run(main())
