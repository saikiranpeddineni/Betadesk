"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
conn = sqlite3.connect(ROOT / "data" / "alphadesk.db")
c = conn.cursor()

c.execute("SELECT ts, mode, payload FROM orders WHERE ts >= '2026-11-05' AND ts < '2026-11-06' AND mode = 'paper' ORDER BY ts ASC")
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

