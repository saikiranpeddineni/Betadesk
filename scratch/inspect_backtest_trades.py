import sqlite3
import pandas as pd
from pathlib import Path

REPO_ROOT = Path("c:/Users/peddi/Desktop/Bots/Betadesk")

# Load backtest trades CSV
csv_path = REPO_ROOT / "scratch" / "backtest_last_10_days_trades.csv"
df = pd.read_csv(csv_path)
print(f"Total trades: {len(df)}")

# Compute real PnL
def calc_pnl(row):
    if row['side'] == 'long':
        return (row['exit_price'] - row['entry_price']) * row['qty']
    else:
        return (row['entry_price'] - row['exit_price']) * row['qty']

df['real_pnl'] = df.apply(calc_pnl, axis=1).round(2)
print("Total Realized PnL sum:", df['real_pnl'].sum())
print("Positive trades:", (df['real_pnl'] > 0).sum())
print("Negative trades:", (df['real_pnl'] <= 0).sum())
print("Win rate:", (df['real_pnl'] > 0).mean() * 100)

print("\nSTRATEGY BREAKDOWN:")
strat = df.groupby("strategy").agg(
    trades=("symbol", "count"),
    wins=("real_pnl", lambda s: (s > 0).sum()),
    win_rate=("real_pnl", lambda s: (s > 0).mean() * 100),
    total_pnl=("real_pnl", "sum"),
    avg_pnl=("real_pnl", "mean"),
).reset_index()
print(strat.sort_values(by="total_pnl", ascending=False).to_string(index=False))

print("\nTOP 10 WINNERS:")
print(df.sort_values(by="real_pnl", ascending=False).head(10)[["symbol", "strategy", "side", "entry_price", "exit_price", "qty", "real_pnl", "exit_reason"]].to_string(index=False))

print("\nTOP 10 LOSERS:")
print(df.sort_values(by="real_pnl", ascending=True).head(10)[["symbol", "strategy", "side", "entry_price", "exit_price", "qty", "real_pnl", "exit_reason"]].to_string(index=False))
