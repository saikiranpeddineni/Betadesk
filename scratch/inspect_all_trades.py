import sqlite3
import json
import pandas as pd

conn = sqlite3.connect('data/alphadesk.db')

# Inspect orders from 2026-09-08
orders_query = """
SELECT id, ts, mode, payload 
FROM orders 
WHERE ts LIKE '2026-09-08%'
ORDER BY ts ASC
"""
orders_df = pd.read_sql_query(orders_query, conn)
print(f"Total orders on 2026-09-08: {len(orders_df)}")

# Inspect trades
trades_query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at LIKE '2026-09-08%'
ORDER BY exit_at ASC
"""
trades_df = pd.read_sql_query(trades_query, conn)
print(f"Total trades on 2026-09-08: {len(trades_df)}")

# Parse trades payload
parsed_trades = []
for idx, row in trades_df.iterrows():
    p = json.loads(row['payload']) if row['payload'] else {}
    parsed_trades.append({**row.to_dict(), **p})
tdf = pd.DataFrame(parsed_trades)

# Let's inspect all trades with key fields
display_cols = ['symbol', 'strategy', 'side', 'qty', 'entry_price', 'exit_price', 'pnl', 'r_multiple', 'entry_at', 'exit_at', 'exit_reason']
print("\nALL 45 TRADES DETAIL:")
for i, r in tdf.iterrows():
    print(f"#{i+1:02d} {r['symbol']:<5} {r['side']:<5} {r.get('strategy','?'):<15} Qty:{r['qty']:<6} In:{r['entry_price']:<8.2f} Out:{r['exit_price']:<8.2f} PnL:${r['pnl']:>7.2f} R:{r.get('r_multiple',0):>5.2f} | {r.get('exit_reason','')}")
