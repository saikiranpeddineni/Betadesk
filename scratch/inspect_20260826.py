import pandas as pd

df = pd.read_csv("scratch/all_10_sessions_simulation.csv")
df_26 = df[df['session'] == '2026-08-26']
print(df_26[['idx', 'symbol', 'strategy', 'side', 'entry_time', 'entry_px', 'orig_qty', 'orig_pnl', 'orig_reason', 'fix_qty', 'fix_pnl', 'fix_reason', 'fix_status', 'delta']].to_string())
