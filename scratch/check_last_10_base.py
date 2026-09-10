import sqlite3
import pandas as pd
import json

conn = sqlite3.connect('data/alphadesk.db')

# Distinct dates in trades
trade_dates = [r[0] for r in conn.execute("SELECT DISTINCT substr(exit_at, 1, 10) FROM trades ORDER BY substr(exit_at, 1, 10) DESC").fetchall() if r[0] != '2026-07-07']
print("Distinct dates in trades (excluding test day 2026-07-07):", trade_dates)

last_10_dates = trade_dates[:10]
print("Last 10 trading sessions:", last_10_dates)

results = []
for d in last_10_dates:
    # 1. Closed trades
    trades = conn.execute(f"SELECT pnl, payload FROM trades WHERE exit_at LIKE '{d}%'").fetchall()
    pnls = [r[0] for r in trades]
    total_pnl = sum(pnls)
    win_cnt = sum(1 for p in pnls if p > 0)
    loss_cnt = sum(1 for p in pnls if p < 0)
    scratch_cnt = sum(1 for p in pnls if p == 0)
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p < 0))
    pf = (gross_win / gross_loss) if gross_loss > 0 else float('nan')
    win_rate = (win_cnt / len(pnls) * 100) if len(pnls) > 0 else 0
    
    # 2. Equity snapshots
    snaps = conn.execute(f"SELECT ts, equity FROM equity_snapshots WHERE ts LIKE '{d}%' ORDER BY ts ASC").fetchall()
    start_eq = snaps[0][1] if snaps else None
    end_eq = snaps[-1][1] if snaps else None
    min_eq = min(s[1] for s in snaps) if snaps else None
    max_eq = max(s[1] for s in snaps) if snaps else None
    eq_change = (end_eq - start_eq) if (start_eq and end_eq) else None
    
    results.append({
        'date': d,
        'trades': len(trades),
        'wins': win_cnt,
        'losses': loss_cnt,
        'win_rate': win_rate,
        'base_pnl': total_pnl,
        'gross_win': gross_win,
        'gross_loss': gross_loss,
        'profit_factor': pf,
        'start_equity': start_eq,
        'end_equity': end_eq,
        'equity_change': eq_change,
        'min_equity': min_eq,
        'max_equity': max_eq
    })

df_summary = pd.DataFrame(results)
print("\n=== Exact Base Code Realized Metrics for Last 10 Sessions ===")
print(df_summary[['date', 'trades', 'wins', 'losses', 'win_rate', 'base_pnl', 'gross_win', 'gross_loss', 'profit_factor', 'equity_change']].to_string(index=False))
print("\nTotal Base PnL over last 10 sessions: $", df_summary['base_pnl'].sum())
