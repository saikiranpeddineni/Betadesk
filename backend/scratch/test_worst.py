import asyncio
from datetime import datetime, UTC
from pathlib import Path
from app.data.manager import DataManager, make_provider
from app.config import get_settings, MODELS_DIR, RiskConfig
from app.backtest.engine import run_backtest, BacktestParams
from app.ai.model import SignalModel
import pandas as pd

async def run_worst():
    settings = get_settings()
    settings.data_provider = 'alpaca'
    provider = make_provider('alpaca', settings)
    data = DataManager(provider, Path('alphadesk.db'))
    model = SignalModel(MODELS_DIR)

    dates = [
        (datetime(2026, 7, 7, 13, 30, tzinfo=UTC), datetime(2026, 7, 7, 20, 0, tzinfo=UTC)),
        (datetime(2026, 7, 21, 13, 30, tzinfo=UTC), datetime(2026, 7, 21, 20, 0, tzinfo=UTC)),
        (datetime(2026, 8, 5, 13, 30, tzinfo=UTC), datetime(2026, 8, 5, 20, 0, tzinfo=UTC))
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
    
    all_trades = []
    
    for start, end in dates:
        print(f'\nRunning backtest for {start.date()}...')
        try:
            risk = RiskConfig(
                risk_per_trade_pct=2.0,
                max_position_pct=100.0,
                max_drawdown_pct=50.0,
                max_daily_loss_pct=25.0,
                max_trades_per_day=50,
                ml_confidence_threshold=0.65,
                consecutive_loss_limit=5
            )
            
            params = BacktestParams(
                symbols=symbols,
                start=start,
                end=end,
                starting_cash=100000.0,
                slippage_bps=2.0,
                use_ml_gate=True,
                strategies=strategies,
                risk=risk
            )
            
            result = await run_backtest(data, model, params)
            print(f"Net Profit: ${result.net_profit:.2f}")
            
            if result.trades:
                df_trades = pd.DataFrame([t.model_dump() for t in result.trades])
                df_trades['date'] = start.date()
                all_trades.append(df_trades)
                
        except Exception as e:
            print(f"Error on {start.date()}: {e}")
            import traceback
            traceback.print_exc()

    if all_trades:
        df_all = pd.concat(all_trades, ignore_index=True)
        df_all.to_csv("scratch/worst_trades.csv", index=False)
        print("\nDumped trades to scratch/worst_trades.csv")

if __name__ == "__main__":
    asyncio.run(run_worst())
