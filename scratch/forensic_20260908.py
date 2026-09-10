import sqlite3
import json
import pandas as pd
import numpy as np

conn = sqlite3.connect('data/alphadesk.db')
cur = conn.cursor()
rows = cur.execute("SELECT * FROM trades WHERE exit_at LIKE '2026-09-08%'").fetchall()
cols = [d[0] for d in cur.description]
print(f"Total trades on 2026-09-08: {len(rows)}")

records = []
for r in rows:
    row_dict = dict(zip(cols, r))
    payload = json.loads(row_dict['payload']) if row_dict.get('payload') else {}
    merged = {**row_dict, **payload}
    records.append(merged)

df = pd.DataFrame(records)
print("Columns available:", df.columns.tolist())

# Numeric conversions
for col in ['pnl', 'pnl_pct', 'r_multiple', 'qty', 'entry_price', 'exit_price']:
    if col in df.columns:
        df[col] = pd.to_numeric(df[col], errors='coerce')

df['entry_at'] = pd.to_datetime(df['entry_at'])
df['exit_at'] = pd.to_datetime(df['exit_at'])
df['duration_min'] = (df['exit_at'] - df['entry_at']).dt.total_seconds() / 60.0

print("\n" + "="*50)
print("EXECUTIVE PNL OVERVIEW FOR 2026-09-08")
print("="*50)
total_pnl = df['pnl'].sum()
win_trades = df[df['pnl'] > 0]
loss_trades = df[df['pnl'] < 0]
scratch_trades = df[df['pnl'] == 0]
gross_profit = win_trades['pnl'].sum()
gross_loss = abs(loss_trades['pnl'].sum())
win_rate = len(win_trades) / len(df) * 100 if len(df) > 0 else 0
profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else np.nan
expectancy = df['pnl'].mean()
avg_win = win_trades['pnl'].mean() if len(win_trades) > 0 else 0
avg_loss = loss_trades['pnl'].mean() if len(loss_trades) > 0 else 0
win_loss_ratio = abs(avg_win / avg_loss) if avg_loss != 0 else np.nan

print(f"Total Trades: {len(df)}")
print(f"Net PnL: ${total_pnl:,.2f}")
print(f"Gross Profit: ${gross_profit:,.2f} ({len(win_trades)} trades)")
print(f"Gross Loss: -${gross_loss:,.2f} ({len(loss_trades)} trades)")
print(f"Scratch Trades: {len(scratch_trades)}")
print(f"Win Rate: {win_rate:.2f}%")
print(f"Profit Factor: {profit_factor:.2f}")
print(f"Expectancy ($/trade): ${expectancy:,.2f}")
print(f"Average Win: ${avg_win:,.2f}")
print(f"Average Loss: ${avg_loss:,.2f}")
print(f"Win/Loss Payoff Ratio: {win_loss_ratio:.2f}")
print(f"Average R: {df['r_multiple'].mean():.2f}R")
print(f"Avg Duration: {df['duration_min'].mean():.1f} mins (min: {df['duration_min'].min():.1f}, max: {df['duration_min'].max():.1f})")

print("\n" + "="*50)
print("BREAKDOWN BY STRATEGY")
print("="*50)
strat = df.groupby('strategy').agg(
    count=('pnl', 'count'),
    wins=('pnl', lambda x: (x > 0).sum()),
    losses=('pnl', lambda x: (x < 0).sum()),
    win_rate=('pnl', lambda x: (x > 0).mean() * 100),
    net_pnl=('pnl', 'sum'),
    gross_win=('pnl', lambda x: x[x > 0].sum()),
    gross_loss=('pnl', lambda x: abs(x[x < 0].sum())),
    avg_pnl=('pnl', 'mean'),
    avg_r=('r_multiple', 'mean'),
    avg_duration=('duration_min', 'mean')
).reset_index()
strat['profit_factor'] = strat['gross_win'] / strat['gross_loss']
print(strat.to_string(index=False))

print("\n" + "="*50)
print("BREAKDOWN BY EXIT REASON")
print("="*50)
exits = df.groupby('exit_reason').agg(
    count=('pnl', 'count'),
    win_rate=('pnl', lambda x: (x > 0).mean() * 100),
    net_pnl=('pnl', 'sum'),
    avg_pnl=('pnl', 'mean'),
    avg_r=('r_multiple', 'mean')
).reset_index()
print(exits.to_string(index=False))

print("\n" + "="*50)
print("BREAKDOWN BY SIDE")
print("="*50)
sides = df.groupby('side').agg(
    count=('pnl', 'count'),
    win_rate=('pnl', lambda x: (x > 0).mean() * 100),
    net_pnl=('pnl', 'sum'),
    avg_pnl=('pnl', 'mean')
).reset_index()
print(sides.to_string(index=False))

print("\n" + "="*50)
print("INDIVIDUAL TRADES SORTED BY ENTRY TIME")
print("="*50)
cols_to_print = ['entry_at', 'exit_at', 'symbol', 'side', 'strategy', 'qty', 'entry_price', 'exit_price', 'pnl', 'r_multiple', 'duration_min', 'exit_reason']
df_sorted = df.sort_values('entry_at')
print(df_sorted[cols_to_print].to_string(index=False))

# Export to CSV for detailed deep dive
df_sorted.to_csv('scratch/forensic_20260908_trades.csv', index=False)
