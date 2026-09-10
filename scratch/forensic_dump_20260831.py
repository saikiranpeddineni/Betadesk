import sqlite3
import json
import pandas as pd

con = sqlite3.connect("data/alphadesk.db")

# Inspect trades
trades = con.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at >= '2026-08-31' ORDER BY exit_at").fetchall()
print(f"=== FULL FORENSIC TRADE DETAILS (2026-08-31) ===")
for r in trades:
    d = json.loads(r[5])
    print(f"\nTrade ID: {r[0]} | Symbol: {r[2]} | PnL: ${r[3]:.2f}")
    for k, v in sorted(d.items()):
        print(f"  {k}: {v}")

# Inspect orders
orders = con.execute("SELECT id, symbol, side, qty, order_type, limit_price, stop_price, status, filled_avg_price, created_at, filled_at FROM orders WHERE created_at >= '2026-08-31' ORDER BY created_at").fetchall()
print(f"\n=== ORDERS TODAY ({len(orders)} total) ===")
for o in orders:
    print(o)
