import json
import sqlite3

conn = sqlite3.connect("data/alphadesk.db")
c = conn.cursor()

c.execute("SELECT ts, mode, payload FROM orders WHERE ts >= '2026-11-05' ORDER BY ts ASC")
rows = c.fetchall()
print("=== NBIS ORDERS ===")
for r in rows:
    p = json.loads(r[2]) if r[2] else {}
    if p.get("symbol") == "NBIS":
        print(r[0], p.get("side"), "qty:", p.get("qty"), "filled:", p.get("filled_qty"), "px:", p.get("filled_avg_price"), "status:", p.get("status"), "cid:", p.get("client_order_id"))

print("\n=== NET ORDERS ===")
for r in rows:
    p = json.loads(r[2]) if r[2] else {}
    if p.get("symbol") == "NET":
        print(r[0], p.get("side"), "qty:", p.get("qty"), "filled:", p.get("filled_qty"), "px:", p.get("filled_avg_price"), "status:", p.get("status"), "cid:", p.get("client_order_id"))

print("\n=== QQQ ORDERS ===")
for r in rows:
    p = json.loads(r[2]) if r[2] else {}
    if p.get("symbol") == "QQQ":
        print(r[0], p.get("side"), "qty:", p.get("qty"), "filled:", p.get("filled_qty"), "px:", p.get("filled_avg_price"), "status:", p.get("status"), "cid:", p.get("client_order_id"))

