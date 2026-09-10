import sqlite3
import json

conn = sqlite3.connect('data/alphadesk.db')
c = conn.cursor()
orders = c.execute("SELECT payload FROM orders WHERE ts >= '2026-09-08' AND ts < '2026-09-09'").fetchall()
print(f"Total orders on 2026-09-08: {len(orders)}")

entries = []
for r in orders:
    p = json.loads(r[0])
    if p.get('leg') == 'entry' and p.get('status') == 'filled':
        sym = p['symbol']
        px = p['filled_avg_price'] or 0.0
        qty = p['filled_qty'] or 0.0
        sl = p.get('stop_loss') or 0.0
        dist = abs(px - sl) if sl else 0.0
        risk = dist * qty
        notional = px * qty
        strat = p.get('strategy')
        time = p.get('filled_at')
        entries.append({
            'sym': sym, 'strat': strat, 'px': px, 'sl': sl, 'dist': dist,
            'dist_pct': (dist / px * 100) if px else 0,
            'qty': qty, 'notional': notional, 'risk': risk, 'time': time
        })

entries.sort(key=lambda x: x['risk'], reverse=True)
print(f"{'SYM':5} | {'STRATEGY':16} | {'PRICE':7} | {'SL':7} | {'DIST':5} ({'PCT':5}) | {'QTY':6} | {'NOTIONAL':9} | {'RISK':8}")
print("-" * 80)
for e in entries:
    print(f"{e['sym']:5} | {e['strat'][:16]:16} | {e['px']:7.2f} | {e['sl']:7.2f} | {e['dist']:5.2f} ({e['dist_pct']:4.1f}%) | {e['qty']:6.0f} | ${e['notional']:8.1f} | ${e['risk']:7.2f}")
