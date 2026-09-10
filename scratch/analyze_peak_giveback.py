import sqlite3
import json
from datetime import datetime

conn = sqlite3.connect('data/alphadesk.db')
c = conn.cursor()
trades = c.execute("SELECT payload FROM trades WHERE exit_at >= '2026-09-08' AND exit_at < '2026-09-09'").fetchall()

bars_conn = sqlite3.connect('data/bars_cache.db')
bars_c = bars_conn.cursor()

results = []
for r in trades:
    p = json.loads(r[0])
    sym = p.get('symbol')
    strat = p.get('strategy')
    pnl = p.get('pnl')
    r_exit = p.get('r_multiple')
    entry_px = p.get('entry_price')
    exit_px = p.get('exit_price')
    qty = p.get('qty')
    entry_at = p.get('entry_at')
    exit_at = p.get('exit_at')
    reason = p.get('exit_reason')
    side = p.get('side', 'long')

    # Get entry order to find stop distance
    o_rows = c.execute("SELECT payload FROM orders WHERE payload LIKE ? AND payload LIKE '%\"leg\":\"entry\"%'", (f'%"{sym}"%',)).fetchall()
    stop_dist = None
    initial_risk = None
    for o_r in o_rows:
        op = json.loads(o_r[0])
        avg_px = op.get('filled_avg_price') or op.get('limit_price') or 0
        if abs(avg_px - entry_px) < 0.05:
            sl = op.get('stop_loss')
            if sl:
                stop_dist = abs(entry_px - sl)
                initial_risk = stop_dist * qty
                break

    if not stop_dist or stop_dist <= 0:
        if r_exit and r_exit != 0:
            stop_dist = abs(exit_px - entry_px) / abs(r_exit)
        else:
            stop_dist = entry_px * 0.01

    t_start = int(datetime.fromisoformat(entry_at.replace('Z', '+00:00')).timestamp())
    t_end = int(datetime.fromisoformat(exit_at.replace('Z', '+00:00')).timestamp())

    b_rows = bars_c.execute(
        "SELECT high, low, ts FROM bars WHERE symbol = ? AND tf = '1Min' AND ts >= ? AND ts <= ?",
        (sym, t_start - 60, t_end + 60)
    ).fetchall()

    if b_rows:
        highs = [b[0] for b in b_rows]
        lows = [b[1] for b in b_rows]
        if side == 'long':
            peak_px = max(highs)
            peak_r = (peak_px - entry_px) / stop_dist
        else:
            peak_px = min(lows)
            peak_r = (entry_px - peak_px) / stop_dist
    else:
        peak_px = max(entry_px, exit_px) if side == 'long' else min(entry_px, exit_px)
        peak_r = max(0.0, r_exit)

    giveback_r = peak_r - r_exit
    giveback_dollars = giveback_r * stop_dist * qty
    results.append({
        'sym': sym, 'strat': strat, 'side': side,
        'entry_px': entry_px, 'peak_px': peak_px, 'exit_px': exit_px,
        'r_exit': r_exit, 'peak_r': peak_r, 'giveback_r': giveback_r,
        'giveback_dollars': giveback_dollars,
        'pnl': pnl, 'qty': qty, 'reason': reason
    })

results.sort(key=lambda x: x['giveback_r'], reverse=True)
print(f"{'SYM':5} | {'STRATEGY':15} | {'PEAK R':7} | {'EXIT R':7} | {'GIVEBACK':9} | {'GB $':9} | {'EXIT PNL':9} | {'REASON':25}")
print("-" * 105)
for res in results:
    print(f"{res['sym']:5} | {res['strat'][:15]:15} | {res['peak_r']:6.2f}R | {res['r_exit']:6.2f}R | {res['giveback_r']:7.2f}R | ${res['giveback_dollars']:8.2f} | ${res['pnl']:8.2f} | {res['reason'][:25]}")
