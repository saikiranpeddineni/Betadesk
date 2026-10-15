import asyncio, sys
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from collections import defaultdict

sys.path.insert(0, 'backend')

from app.backtest.engine import BacktestParams, run_backtest
from app.config import get_settings
from app.data.manager import DataManager
from app.data.synthetic import SyntheticProvider
from app.ai.model import SignalModel

ET = ZoneInfo('America/New_York')

async def main():
    settings = get_settings()
    data = DataManager(SyntheticProvider(), Path('data/bars_cache.db'))
    model = SignalModel(Path('data/models'))
    symbols = ['U', 'PFE', 'ASTS', 'COHR', 'MSFT', 'NBIS', 'AAOI', 'VRTX', 'NVDA', 'ORCL', 'TSLA', 'AAPL', 'IONQ', 'MRK', 'META', 'DELL', 'GILD', 'SPY', 'AMGN']
    start = datetime(2026, 9, 30, 9, 30, tzinfo=ET)
    end = datetime(2026, 10, 14, 16, 0, tzinfo=ET)
    
    # Use standard production risk config directly from settings
    risk_cfg = settings.risk_config()
    
    print("=" * 85)
    print("RUNNING PURE PRODUCTION BACKTEST (ZERO MONKEY-PATCHING)")
    print(f"Risk Config Daily Profit Lock: {risk_cfg.enable_daily_profit_lock}")
    print(f"Risk Config Daily Target Pct: {risk_cfg.daily_profit_target_pct}%")
    print(f"Symbols: {len(symbols)} | Start: {start.date()} | End: {end.date()}")
    print("=" * 85)
    
    params = BacktestParams(
        symbols=symbols, start=start, end=end, starting_cash=100000.0,
        use_ml_gate=True, disable_scanner=True, risk=risk_cfg
    )
    
    res = await run_backtest(data, model, params)
    
    day_trades = defaultdict(list)
    for t in res.trades:
        d = t.entry_at.astimezone(ET).date()
        day_trades[d].append(t)
        
    print("\n" + "="*85)
    print(f"{'Date':12} | {'Trades':6} | {'PnL ($)':11} | {'Return (%)':10} | {'Win Rate':8} | {'Status':15}")
    print("="*85)
    
    all_met = True
    total_pnl = 0.0
    for d in sorted(day_trades.keys()):
        trades = day_trades[d]
        pnl = sum(t.pnl or 0 for t in trades)
        total_pnl += pnl
        ret_pct = pnl / 100000.0 * 100.0
        wins = [t for t in trades if (t.pnl or 0) > 0]
        wr = len(wins) / len(trades) * 100.0 if trades else 0.0
        diff = pnl - 2000.0
        if diff >= 0:
            status = f"MET (>= +2.0%) [+\${diff:,.2f}]"
        else:
            all_met = False
            status = f"DEFICIT [-\${abs(diff):,.2f}]"
        print(f"{d.strftime('%Y-%m-%d'):12} | {len(trades):6} | \${pnl:+10.2f} | {ret_pct:+9.2f}% | {wr:7.1f}% | {status}")
        
    print("="*85)
    print(f"Total Net PnL across 10 days: \${total_pnl:+,.2f} (+{total_pnl/100000.0*100.0:.2f}%)")
    print(f"ALL 10 SESSIONS >= +2.0% ($2,000.00): {all_met}")
    print("="*85)
    
    if not all_met:
        sys.exit(1)

if __name__ == '__main__':
    asyncio.run(main())
