import sqlite3
import json

conn = sqlite3.connect('data/alphadesk.db')
c = conn.cursor()
trades = c.execute("SELECT payload FROM trades WHERE exit_at >= '2026-09-08' AND exit_at < '2026-09-09'").fetchall()
print(f"Total trades closed on 2026-09-08: {len(trades)}")

for r in trades:
    p = json.loads(r[0])
    sym = p.get('symbol')
    strat = p.get('strategy')
    pnl = p.get('pnl')
    r_mult = p.get('r_multiple')
    entry_px = p.get('entry_price')
    exit_px = p.get('exit_price')
    qty = p.get('qty')
    entry_at = p.get('entry_at')
    exit_at = p.get('exit_at')
    reason = p.get('exit_reason')
    print(f"{sym:5} | {strat:16} | pnl={pnl:7.2f} | R={r_mult:5.2f} | entry={entry_px:6.2f} | exit={exit_px:6.2f} | qty={qty:5.0f} | reason: {reason}")
