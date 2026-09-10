import sqlite3
import pandas as pd
import json

conn = sqlite3.connect('data/alphadesk.db')
cur = conn.cursor()

# 1. Distinct dates in trades
trade_dates = cur.execute("""
    SELECT DISTINCT substr(exit_at, 1, 10) as dt, COUNT(*) as cnt, SUM(pnl) as total_pnl
    FROM trades 
    GROUP BY dt 
    ORDER BY dt DESC
""").fetchall()

print("=== Distinct Dates in trades table ===")
for row in trade_dates:
    print(f"Date: {row[0]} | Trades: {row[1]:3d} | Realized PnL: ${row[2]:,.2f}")

# 2. Distinct dates in equity_snapshots
snap_dates = cur.execute("""
    SELECT DISTINCT substr(ts, 1, 10) as dt, COUNT(*) as cnt, MIN(equity) as min_eq, MAX(equity) as max_eq
    FROM equity_snapshots 
    GROUP BY dt 
    ORDER BY dt DESC
""").fetchall()

print("\n=== Distinct Dates in equity_snapshots table ===")
for row in snap_dates:
    print(f"Date: {row[0]} | Snaps: {row[1]:4d} | Min Eq: ${row[2]:,.2f} | Max Eq: ${row[3]:,.2f}")

# 3. Check backtest_runs
bt_runs = cur.execute("SELECT id, created_at, summary FROM backtest_runs ORDER BY id DESC LIMIT 10").fetchall()
print(f"\n=== Latest 10 backtest_runs ===")
for r in bt_runs:
    print(f"ID: {r[0]} | Created: {r[1]} | Summary: {r[2][:80] if r[2] else 'None'}")
