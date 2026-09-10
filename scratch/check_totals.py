import pandas as pd
df = pd.read_csv('scratch/forensic_20260908_trades.csv')
print("Total trades:", len(df))
print("Sum of PnL:", df['pnl'].sum())
print("Positive PnL:", df[df['pnl'] > 0]['pnl'].sum(), f"({(df['pnl'] > 0).sum()} trades)")
print("Negative PnL:", df[df['pnl'] < 0]['pnl'].sum(), f"({(df['pnl'] < 0).sum()} trades)")
print("Gross win:", df[df['pnl'] > 0]['pnl'].sum())
print("Gross loss:", abs(df[df['pnl'] < 0]['pnl'].sum()))
print("Profit factor:", df[df['pnl'] > 0]['pnl'].sum() / abs(df[df['pnl'] < 0]['pnl'].sum()))
