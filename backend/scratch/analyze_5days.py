import asyncio
import pandas as pd
from datetime import datetime, UTC, time
from zoneinfo import ZoneInfo
from pathlib import Path

from app.config import get_settings, MODELS_DIR
from app.backtest.engine import run_backtest, BacktestParams
from app.data.manager import DataManager, make_provider
from app.ai.model import SignalModel

ET = ZoneInfo("America/New_York")

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    model = SignalModel(MODELS_DIR)
    
    # 5 days: Aug 17 to Aug 21
    start_dt = datetime(2026, 8, 17, 9, 30, tzinfo=UTC)
    end_dt = datetime(2026, 8, 21, 16, 0, tzinfo=UTC)
    
    params = BacktestParams(
        start=start_dt,
        end=end_dt,
        symbols=["AAPL", "AMZN", "MSFT", "GOOGL", "META", "NVDA", "TSLA", "AMD", "MU", "INTC", "SNDK", "QQQ", "SPY"],
        initial_capital=100000.0,
        risk_per_trade_pct=0.5,
        use_ml_gate=False
    )
    
    print(f"Running backtest from {params.start} to {params.end}...")
    result = await run_backtest(data, model, params)
    
    if not result.trades:
        print("No trades taken.")
        return
        
    trades_df = pd.DataFrame([t.model_dump() for t in result.trades])
    
    results = []
    
    for i, t in trades_df.iterrows():
        # group logic like before is harder here without a common trade ID if they are scaled out.
        # But we can just calculate peak for each trade entry-exit independently, 
        # or we just look until EOD from entry time.
        
        entry_time = t["entry_at"].astimezone(UTC)
        end_of_day = datetime.combine(entry_time.astimezone(ET).date(), time(16, 0), tzinfo=ET).astimezone(UTC)
        
        raw = await data.history(t["symbol"], "1Min", entry_time, end_of_day)
        if raw.empty:
            continue
            
        qty = t["qty"]
        entry_px = t["entry_price"]
        realized_pnl = t["pnl"]
        
        if t["side"] == "long":
            peak_px = raw["high"].max()
            peak_pnl = (peak_px - entry_px) * qty
        else:
            peak_px = raw["low"].min()
            peak_pnl = (entry_px - peak_px) * qty
            
        results.append({
            "Date": entry_time.astimezone(ET).strftime("%b %d"),
            "EntryTime": entry_time.astimezone(ET).strftime("%H:%M"),
            "Symbol": t["symbol"],
            "Side": t["side"],
            "Strategy": t["strategy"],
            "Qty": qty,
            "Realized": realized_pnl,
            "Peak": peak_pnl,
            "Missed": peak_pnl - realized_pnl,
            "ExitReason": t["exit_reason"]
        })
        
    res_df = pd.DataFrame(results)
    res_df = res_df.sort_values("Missed", ascending=False)
    
    print("\nDetailed MFE Analysis (Last 5 Days):")
    print(res_df.to_string(index=False))
    
    print(f"\nTotal Realized PnL: ${res_df['Realized'].sum():.2f}")
    print(f"Total Peak PnL: ${res_df['Peak'].sum():.2f}")
    print(f"Total Missed: ${res_df['Missed'].sum():.2f}")

if __name__ == "__main__":
    asyncio.run(main())
