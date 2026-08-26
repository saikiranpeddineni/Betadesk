import sqlite3, json
con = sqlite3.connect(r"data/alphadesk.db")
print("=== ORDERS TODAY ===")
rows = con.execute("SELECT ts, mode, payload FROM orders WHERE ts >= '2026-08-25' ORDER BY ts").fetchall()
print(f"count: {len(rows)}")
for r in rows:
    d = json.loads(r[2])
    print(r[0], r[1], d.get("symbol"), d.get("side"), d.get("qty"), "@", d.get("order_type"), d.get("limit_price", ""), d.get("strategy", ""), d.get("status", ""))
print("=== ORDERS LAST NIGHT (after 2026-08-24 17:00 UTC) ===")
rows = con.execute("SELECT ts, mode, payload FROM orders WHERE ts >= '2026-08-24 17:00' ORDER BY ts").fetchall()
print(f"count: {len(rows)}")
for r in rows[:30]:
    d = json.loads(r[2])
    print(r[0], r[1], d.get("symbol"), d.get("side"), d.get("qty"), d.get("strategy", ""), d.get("status",""))
print("=== EQUITY SNAPSHOTS TODAY ===")
for r in con.execute("SELECT ts, mode, equity, cash FROM equity_snapshots WHERE ts >= '2026-08-25' ORDER BY ts").fetchall():
    print(r)
print("=== EQUITY SNAPSHOTS LAST 5 OF EACH MODE YESTERDAY ===")
for r in con.execute("SELECT ts, mode, equity FROM equity_snapshots WHERE ts >= '2026-08-24' AND ts < '2026-08-25' ORDER BY ts").fetchall()[-10:]:
    print(r)
