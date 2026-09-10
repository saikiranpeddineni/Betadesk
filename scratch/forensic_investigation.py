import sqlite3
import json
import pandas as pd

con = sqlite3.connect("data/alphadesk.db")

# Inspect AEHL
print("=== AEHL ORDERS IN DB ===")
rows = con.execute("SELECT ts, mode, payload FROM orders WHERE payload LIKE '%AEHL%' ORDER BY ts").fetchall()
for r in rows:
    p = json.loads(r[2])
    print(f"TS: {r[0]} | Mode: {r[1]} | Side: {p.get('side')} | Qty: {p.get('qty')} | FillPx: {p.get('filled_avg_price')} | Stop: {p.get('stop_loss')} | Status: {p.get('status')} | Reason: {p.get('reason')}")

print("\n=== AEHL TRADES IN DB ===")
rows = con.execute("SELECT id, exit_at, pnl, payload FROM trades WHERE symbol = 'AEHL'").fetchall()
for r in rows:
    p = json.loads(r[3])
    print(f"ID: {r[0]} | ExitAt: {r[1]} | PnL: {r[2]} | EntryAt: {p.get('entry_at')} | EntryPx: {p.get('entry_price')} | ExitPx: {p.get('exit_price')} | R: {p.get('r_multiple')} | Strat: {p.get('strategy')} | Reason: {p.get('exit_reason')}")
