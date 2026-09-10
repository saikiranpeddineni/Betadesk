import pandas as pd

df = pd.read_csv("scratch/all_10_sessions_simulation.csv")
print("Total rows:", len(df))

# Inspect 2026-08-26
print("\n=== Trades on 2026-08-26 ===")
df_26 = df[df['session'] == '2026-08-26']
print(df_26[['idx', 'symbol', 'strategy', 'side', 'orig_qty', 'orig_pnl', 'orig_reason', 'fix_qty', 'fix_pnl', 'fix_reason', 'fix_status', 'delta']].to_string())

# Inspect 2026-09-01
print("\n=== Trades on 2026-09-01 ===")
df_01 = df[df['session'] == '2026-09-01']
print(df_01[['idx', 'symbol', 'strategy', 'side', 'orig_qty', 'orig_pnl', 'orig_reason', 'fix_qty', 'fix_pnl', 'fix_reason', 'fix_status', 'delta']].to_string())

# Calculate Win Rate and Profit Factor for each session in Base vs New
session_stats = []
for sess in sorted(df['session'].unique(), reverse=True):
    sub = df[df['session'] == sess]
    b_wins = sub[sub['orig_pnl'] > 0]['orig_pnl'].sum()
    b_loss = abs(sub[sub['orig_pnl'] < 0]['orig_pnl'].sum())
    b_pf = (b_wins / b_loss) if b_loss > 0 else float('nan')
    b_wr = (sub['orig_pnl'] > 0).mean() * 100
    
    n_wins = sub[sub['fix_pnl'] > 0]['fix_pnl'].sum()
    n_loss = abs(sub[sub['fix_pnl'] < 0]['fix_pnl'].sum())
    n_pf = (n_wins / n_loss) if n_loss > 0 else float('nan')
    active_n = sub[sub['fix_qty'] > 0]
    n_wr = (active_n['fix_pnl'] > 0).mean() * 100 if len(active_n) > 0 else 0
    
    session_stats.append({
        'session': sess,
        'trades': len(sub),
        'base_pnl': sub['orig_pnl'].sum(),
        'base_wr': b_wr,
        'base_pf': b_pf,
        'new_pnl': sub['fix_pnl'].sum(),
        'new_wr': n_wr,
        'new_pf': n_pf,
        'delta_pnl': sub['delta'].sum()
    })

df_stats = pd.DataFrame(session_stats)
print("\n=== Detailed Session Statistics ===")
print(df_stats.to_string(index=False))
