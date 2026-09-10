import sqlite3
import json
import pandas as pd
import numpy as np

con = sqlite3.connect("data/alphadesk.db")
query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-27' 
ORDER BY exit_at
"""
rows = con.execute(query).fetchall()
trades = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    d['id'] = t_id
    d['exit_at'] = exit_at
    d['session_date'] = exit_at[:10]
    d['symbol'] = sym
    d['pnl'] = pnl
    d['mode'] = mode
    trades.append(d)

df = pd.DataFrame(trades)

print("=" * 80)
print("             5-SESSION METRICS TABLE (2026-08-27 TO 2026-09-03)")
print("=" * 80)
session_summary = []
for s, g in df.groupby('session_date'):
    wins = g[g['pnl'] > 0]
    losses = g[g['pnl'] < 0]
    be = g[g['pnl'] == 0]
    net = g['pnl'].sum()
    gp = wins['pnl'].sum()
    gl = losses['pnl'].sum()
    pf = abs(gp/gl) if gl != 0 else np.nan
    wr = len(wins)/len(g)*100
    avg_w = wins['pnl'].mean() if len(wins) > 0 else 0
    avg_l = losses['pnl'].mean() if len(losses) > 0 else 0
    payoff = abs(avg_w / avg_l) if avg_l != 0 else 0
    session_summary.append({
        'Date': s,
        'Trades': len(g),
        'Wins': len(wins),
        'Losses': len(losses),
        'BE': len(be),
        'Win%': f"{wr:.1f}%",
        'Gross Win': f"${gp:,.2f}",
        'Gross Loss': f"${gl:,.2f}",
        'Net PnL': f"${net:,.2f}",
        'Avg Win': f"${avg_w:.2f}",
        'Avg Loss': f"${avg_l:.2f}",
        'Payoff': f"{payoff:.2f}",
        'PF': f"{pf:.2f}"
    })

print(pd.DataFrame(session_summary).to_string(index=False))

total_wins = df[df['pnl'] > 0]
total_losses = df[df['pnl'] < 0]
total_net = df['pnl'].sum()
total_gp = total_wins['pnl'].sum()
total_gl = total_losses['pnl'].sum()
total_pf = abs(total_gp / total_gl) if total_gl != 0 else np.nan
print("-" * 80)
print(f"TOTAL: Trades={len(df)} | W={len(total_wins)} ({len(total_wins)/len(df)*100:.1f}%) | L={len(total_losses)} | GrossWin=${total_gp:,.2f} | GrossLoss=${total_gl:,.2f} | NetPnL=${total_net:,.2f} | PF={total_pf:.2f}")
print("=" * 80)

print("\n" + "=" * 80)
print("                     STRATEGY BREAKDOWN (LAST 5 SESSIONS)")
print("=" * 80)
strat_summary = []
for strat, g in df.groupby('strategy'):
    wins = g[g['pnl'] > 0]
    losses = g[g['pnl'] < 0]
    be = g[g['pnl'] == 0]
    net = g['pnl'].sum()
    gp = wins['pnl'].sum()
    gl = losses['pnl'].sum()
    pf = abs(gp/gl) if gl != 0 else np.nan
    wr = len(wins)/len(g)*100
    avg_w = wins['pnl'].mean() if len(wins) > 0 else 0
    avg_l = losses['pnl'].mean() if len(losses) > 0 else 0
    strat_summary.append({
        'Strategy': strat,
        'Trades': len(g),
        'Wins': len(wins),
        'Losses': len(losses),
        'BE': len(be),
        'Win%': f"{wr:.1f}%",
        'Gross Win': f"${gp:,.2f}",
        'Gross Loss': f"${gl:,.2f}",
        'Net PnL': f"${net:,.2f}",
        'Avg Win': f"${avg_w:.2f}",
        'Avg Loss': f"${avg_l:.2f}",
        'PF': f"{pf:.2f}"
    })
print(pd.DataFrame(strat_summary).sort_values(by='Net PnL').to_string(index=False))

print("\n" + "=" * 80)
print("                     EXIT REASON BREAKDOWN (LAST 5 SESSIONS)")
print("=" * 80)
exit_summary = []
for reason, g in df.groupby('exit_reason'):
    wins = g[g['pnl'] > 0]
    losses = g[g['pnl'] < 0]
    net = g['pnl'].sum()
    gp = wins['pnl'].sum()
    gl = losses['pnl'].sum()
    exit_summary.append({
        'Exit Reason': reason[:45],
        'Trades': len(g),
        'Wins': len(wins),
        'Losses': len(losses),
        'Net PnL': net,
        'Gross Win': gp,
        'Gross Loss': gl
    })
exit_df = pd.DataFrame(exit_summary).sort_values(by='Net PnL')
for _, row in exit_df.iterrows():
    print(f"{row['Exit Reason']:<45} | N={row['Trades']:2d} (W:{row['Wins']:2d} L:{row['Losses']:2d}) | Net: ${row['Net PnL']:>9.2f} | GP: ${row['Gross Win']:>8.2f} | GL: ${row['Gross Loss']:>9.2f}")
