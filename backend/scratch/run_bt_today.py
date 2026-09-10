import asyncio
from datetime import date
from app.config import get_settings
from app.backtest.engine import run_backtest, BacktestParams

async def main():
    settings = get_settings()
    settings.mode = "demo"
    settings.data_provider = "alpaca"
    
    params = BacktestParams(
        symbols=["MU", "TSLA", "META", "SPY", "QQQ", "AMD", "NVDA", "AAPL", "SKHY", "MSFT", "NBIS"],
        start=date(2026, 8, 20),
        end=date(2026, 8, 20),
        initial_capital=100000.0,
        disable_scanner=False
    )
    
    print("Running backtest for today...")
    df, trades, final_equity = await run_backtest(params, settings)
    print(f"Total trades: {len(trades)}")
    print(f"Final Equity: {final_equity}")
    pnl = sum(t.pnl for t in trades)
    print(f"Total PnL: {pnl}")
    
    if len(trades) > 0:
        print("Trades:")
        for t in trades:
            print(f"{t.entry_at} - {t.symbol} {t.side} qty={t.qty} pnl={t.pnl}")

if __name__ == "__main__":
    asyncio.run(main())
