import sqlite3
import json
import datetime

con = sqlite3.connect("data/alphadesk.db")

tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
print("Tables in alphadesk.db:", tables)

# Check app_settings
print("\n--- APP SETTINGS ---")
for k, v in con.execute("SELECT key, value FROM app_settings").fetchall():
    if "risk" in k or "state" in k or "status" in k:
        print(f"{k}: {v[:200] if len(v) > 200 else v}")

# Check recent orders
print("\n--- RECENT ORDERS TODAY ---")
orders = con.execute("SELECT id, symbol, side, qty, status, created_at FROM orders ORDER BY created_at DESC LIMIT 20").fetchall()
for o in orders:
    print(o)

# Check recent logs
if "logs" in tables:
    print("\n--- RECENT LOGS (LAST 30) ---")
    logs = con.execute("SELECT level, module, message, created_at FROM logs ORDER BY id DESC LIMIT 30").fetchall()
    for l in logs:
        print(f"[{l[3]}] [{l[0]}] [{l[1]}] {l[2]}")

# Check trades today
print("\n--- TRADES TODAY ---")
trades = con.execute("SELECT id, symbol, pnl, exit_at, payload FROM trades WHERE exit_at LIKE '2026-09-09%' ORDER BY exit_at DESC").fetchall()
for t in trades:
    print(t[:4])

con.close()
