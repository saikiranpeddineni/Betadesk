import pandas as pd

df = pd.read_csv('scratch/latest_code_vs_legacy_138_trades.csv')
summary = df.groupby('session').agg(
    trades=('orig_pnl', 'count'),
    orig_pnl=('orig_pnl', 'sum'),
    fix_pnl=('fix_pnl', 'sum'),
    delta=('delta', 'sum')
).reset_index()

print("=== Sessions in latest_code_vs_legacy_138_trades.csv ===")
print(summary.to_string(index=False))
print("\nTotals:")
print(f"Orig PnL: ${summary['orig_pnl'].sum():,.2f}")
print(f"Fix PnL: ${summary['fix_pnl'].sum():,.2f}")
print(f"Delta: +${summary['delta'].sum():,.2f}")
