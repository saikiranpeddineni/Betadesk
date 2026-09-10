import sqlite3
import json
import pandas as pd
import re

# Load trades
conn = sqlite3.connect('data/alphadesk.db')
cur = conn.cursor()
trades_rows = cur.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at LIKE '2026-09-08%'").fetchall()

trades = []
for r in trades_rows:
    p = json.loads(r[5]) if r[5] else {}
    trades.append({
        'id': r[0],
        'exit_at': r[1],
        'symbol': r[2],
        'pnl': float(r[3]),
        'mode': r[4],
        **p
    })

df_trades = pd.DataFrame(trades)

# Load orders
orders_rows = cur.execute("SELECT id, ts, mode, payload FROM orders WHERE ts LIKE '2026-09-08%'").fetchall()
orders = []
for r in orders_rows:
    p = json.loads(r[3]) if r[3] else {}
    orders.append({
        'order_id': r[0],
        'ts': r[1],
        **p
    })
df_orders = pd.DataFrame(orders)

print(f"Loaded {len(df_trades)} trades and {len(df_orders)} orders.")

# Check log file for peak R or trailing stop mentions
log_path = 'scratch/20260908_full_log.txt'
log_lines = []
try:
    with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
        log_lines = f.readlines()
    print(f"Loaded {len(log_lines)} lines from {log_path}")
except Exception as e:
    print(f"Could not load log: {e}")

# Check lines mentioning symbols or peak
peak_mentions = [line for line in log_lines if any(k in line.lower() for k in ['peak', 'trailing', 'runner', 'scale', 'lock', 'giveback', 'high'])]
print(f"Lines mentioning peak/trailing/runner: {len(peak_mentions)}")
for line in peak_mentions[:10]:
    print("  LOG:", line.strip())

# Group trades by position/entry
print("\nUnique symbols traded:", df_trades['symbol'].unique())
print("Total trades count:", len(df_trades))
