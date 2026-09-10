import asyncio
from app.backtest.engine import run_backtest
from app.config import get_settings
from datetime import date

async def main():
    settings = get_settings()
    settings.mode = "demo"
    settings.data_provider = "synthetic"
    
    # We want to test on historical data from Alpaca/Yahoo, so let's use paper + yahoo/alpaca if possible
    # Wait, the best way to get exact trades is to run backtest via the engine.
    
    print("Running backtest for MU on July 2")
    try:
        from app.backtest.engine import BacktestParams
        params = BacktestParams(
            symbols=["MU", "TSLA", "META", "SPY", "QQQ", "AMD", "NVDA"],
            start=date(2026, 7, 2),
            end=date(2026, 7, 2),
            initial_capital=100000.0,
            disable_scanner=False
        )
        result = await run_backtest(params)
        for t in result["trades"]:
            if t["symbol"] == "MU":
                print(f"Trade: {t['symbol']} {t['side']} at {t['entry_time']} for {t['pnl_amount']}")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(main())
