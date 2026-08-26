import sqlite3
import json

con = sqlite3.connect('data/alphadesk.db')
con.row_factory = sqlite3.Row
cur = con.cursor()

print("=== ORDERS 2026-08-25 (all) ===")
cur.execute("SELECT ts, mode, payload FROM orders WHERE ts LIKE '2026-08-25%' ORDER BY ts")
for r in cur.fetchall():
    p = json.loads(r['payload'])
    print(f"{r['ts']} | {json.dumps(p)[:200]}")

print("\n=== PHANTOM LOSS CHECK: any SPY/QQQ/AVGO/TSLA/MSFT/RIVN trades recently? ===")
cur.execute("""
    SELECT exit_at, symbol, pnl, payload FROM trades
    WHERE symbol IN ('SPY','QQQ','AVGO','TSLA','MSFT','RIVN') AND exit_at >= '2026-08-20'
    ORDER BY exit_at
""")
for r in cur.fetchall():
    p = json.loads(r['payload'])
    print(f"{r['exit_at']} {r['symbol']} pnl={r['pnl']:+.2f} strat={p.get('strategy')} entry_at={p.get('entry_at')}")

# equity before/after 19:36 IST = 14:06 UTC
print("\n=== EQUITY AROUND 14:00-14:10 UTC ===")
cur.execute("SELECT ts, equity FROM equity_snapshots WHERE ts LIKE '2026-08-25 14:0%' ORDER BY ts LIMIT 15")
for r in cur.fetchall():
    print(r['ts'], r['equity'])
