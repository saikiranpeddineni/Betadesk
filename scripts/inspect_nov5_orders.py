"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import sqlite3
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parent.parent
conn = sqlite3.connect(ROOT / "data" / "alphadesk.db")
c = conn.cursor()

c.execute("SELECT id, ts, mode, payload FROM orders WHERE ts >= '2026-11-05' AND ts < '2026-11-06' AND mode = 'paper' ORDER BY ts ASC")
orders = c.fetchall()

print(f"Total orders on Nov 5: {len(orders)}")
for o in orders:
    p = json.loads(o[3]) if o[3] else {}
    sym = p.get("symbol")
    side = p.get("side")
    qty = p.get("qty")
    filled_qty = p.get("filled_qty")
    filled_avg_price = p.get("filled_avg_price")
    status = p.get("status")
    otype = p.get("type") or p.get("order_type")
    limit_price = p.get("limit_price")
    stop_price = p.get("stop_price")
    client_id = p.get("client_order_id")
    print(f"{o[1]} | {sym:<5} | {side:<4} | qty={qty} | filled={filled_qty} | px={filled_avg_price} | stop={stop_price} | status={status} | type={otype} | cid={client_id}")
