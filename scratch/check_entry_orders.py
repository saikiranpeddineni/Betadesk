import sqlite3
import json

conn = sqlite3.connect('data/alphadesk.db')
cur = conn.cursor()
orders = cur.execute("SELECT payload FROM orders WHERE ts LIKE '2026-09-08%'").fetchall()

print(f"Total orders: {len(orders)}")
for o in orders:
    p = json.loads(o[0])
    sym = p.get('symbol')
    strat = p.get('strategy')
    qty = p.get('qty')
    px = p.get('filled_avg_price')
    sl = p.get('stop_loss')
    side = p.get('side')
    leg = p.get('leg')
    if leg == 'entry':
        print(f"ENTRY: {sym:<5} {side:<5} {strat:<15} Qty:{qty:<6} Px:{px} SL:{sl} Reason:{p.get('reason')}")
