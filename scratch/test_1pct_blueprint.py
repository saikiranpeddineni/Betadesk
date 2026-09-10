import pandas as pd
import numpy as np

df = pd.read_csv("scratch/all_10_sessions_simulation.csv")
print(f"Total trades: {len(df)}")

# Parse entry hour
df['entry_hour'] = pd.to_datetime(df['entry_time'], format='%H:%M:%S', errors='coerce').dt.hour
df['entry_min'] = pd.to_datetime(df['entry_time'], format='%H:%M:%S', errors='coerce').dt.minute
df['time_dec'] = df['entry_hour'] + df['entry_min'] / 60.0

# 1. Morning Only: 09:30 to 11:30 ET
is_morning = (df['time_dec'] >= 9.5) & (df['time_dec'] <= 11.5)

# 2. Quality Strategies Only: gap_and_go, momentum, morning orb
is_quality_strat = df['strategy'].isin(['gap_and_go', 'momentum', 'orb'])

# Filtered dataset
df_focused = df[is_morning & is_quality_strat & (df['fix_qty'] > 0)].copy()

print(f"\nFiltered high-conviction trades: {len(df_focused)} out of {len(df)}")

# Let's inspect session by session
sessions = sorted(df['session'].unique(), reverse=True)
res = []

for s in sessions:
    sub_base = df[df['session'] == s]
    sub_new = df_focused[df_focused['session'] == s]
    
    base_pnl = sub_base['orig_pnl'].sum()
    focused_pnl = sub_new['fix_pnl'].sum()
    wins = (sub_new['fix_pnl'] > 0).sum()
    losses = (sub_new['fix_pnl'] < 0).sum()
    wr = (wins / len(sub_new) * 100) if len(sub_new) > 0 else 0
    
    res.append({
        'session': s,
        'base_trades': len(sub_base),
        'base_pnl': base_pnl,
        'focused_trades': len(sub_new),
        'focused_pnl': focused_pnl,
        'win_rate': wr,
        'wins': wins,
        'losses': losses
    })

df_res = pd.DataFrame(res)
print("\n=== HIGH CONVICTION MORNING CORE (10 SESSIONS) ===")
print(df_res.to_string(index=False))

print("\nTotals:")
print(f"Base Total P&L:    ${df_res['base_pnl'].sum():,.2f}")
print(f"Focused Total P&L: ${df_res['focused_pnl'].sum():,.2f}")
print(f"Focused Win Rate:  {df_focused[df_focused['fix_pnl'] > 0]['fix_pnl'].count() / len(df_focused) * 100:.1f}%")
f_wins = df_focused[df_focused['fix_pnl'] > 0]['fix_pnl']
f_loss = df_focused[df_focused['fix_pnl'] < 0]['fix_pnl']
print(f"Avg Win: ${f_wins.mean():.2f} | Avg Loss: ${f_loss.mean():.2f} | Profit Factor: {f_wins.sum()/abs(f_loss.sum()):.2f}")
