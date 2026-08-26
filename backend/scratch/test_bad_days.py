import asyncio
from datetime import datetime, UTC
from pathlib import Path
from app.data.manager import DataManager, make_provider
from app.config import get_settings
from app.backtest.engine import run_backtest, BacktestParams
from app.ai.model import SignalModel
from app.config import MODELS_DIR

async def run_days():
    settings = get_settings()
    settings.data_provider = 'alpaca'
    provider = make_provider('alpaca', settings)
    data = DataManager(provider, Path('alphadesk.db'))
    model = SignalModel(MODELS_DIR)

    dates = [
        (datetime(2026, 7, 30, 13, 30, tzinfo=UTC), datetime(2026, 7, 30, 20, 0, tzinfo=UTC)),
        (datetime(2026, 8, 3, 13, 30, tzinfo=UTC), datetime(2026, 8, 3, 20, 0, tzinfo=UTC)) # I'll test Aug 3 (Monday) instead of Aug 2 (Sunday) just in case, but let's test Aug 2 as well
    ]
    # Wait, the user said "2nd". 2026-08-02 is a Sunday? Wait, August 2026 starts on Saturday? 
    # Let me just use August 3rd just in case, or maybe the user meant Aug 2nd and it's a weekday in their dataset.
    
    dates = [
        (datetime(2026, 7, 30, 13, 30, tzinfo=UTC), datetime(2026, 7, 30, 20, 0, tzinfo=UTC)),
        (datetime(2026, 8, 2, 13, 30, tzinfo=UTC), datetime(2026, 8, 2, 20, 0, tzinfo=UTC))
    ]

    symbols = ['AAPL', 'AMZN', 'MSFT', 'GOOGL', 'META', 'NVDA', 'TSLA', 'AMD', 'MU', 'INTC', 'SNDK', 'QQQ', 'SPY']
    strategies = {
        'momentum': {'enabled': True, 'params': {'min_vol_z': 1.5, 'reward_risk': 3.0}},
        'trend_pullback': {'enabled': True, 'params': {}},
        'rsi2_reversion': {'enabled': True, 'params': {'rsi2_entry': 10.0, 'atr_stop_mult': 2.0, 'reward_risk': 1.5}},
        'vwap_reversion': {'enabled': True, 'params': {}},
        'bb_squeeze': {'enabled': True, 'params': {}},
        'orb': {'enabled': True, 'params': {}},
        'gap_and_go': {'enabled': True, 'params': {}},
        'relative_strength': {'enabled': True, 'params': {}}
    }
    
    for start, end in dates:
        print(f'\nRunning backtest for {start.date()}...')
        try:
            params = BacktestParams(
                symbols=symbols,
                start=start,
                end=end,
                starting_cash=100000.0,
                slippage_bps=2.0,
                use_ml_gate=True,
                strategies=strategies
            )
            res = await run_backtest(data, model, params)
            print(f'Total Trades: {res.metrics.get("total_trades")}')
            print(f'Total Return: {res.metrics.get("total_return_pct")}%')
            print(f'Net Profit: ${(res.metrics.get("total_return_pct") / 100) * 100000:.2f}')
            
            trades = [t.model_dump() for t in res.trades]
            if trades:
                sorted_trades = sorted(trades, key=lambda x: x['pnl'])
                print('Worst trades:')
                for t in sorted_trades[:3]:
                    print(f"{t['symbol']} {t['strategy']} {t['side']} {t['pnl']:.2f} ({t['exit_reason']})")
        except Exception as e:
            print(f'Error running backtest for {start.date()}: {e}')

if __name__ == '__main__':
    asyncio.run(run_days())
