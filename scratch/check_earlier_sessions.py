import json
import sqlite3
import pandas as pd

con = sqlite3.connect("data/alphadesk.db")

query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-24' AND exit_at < '2026-08-27'
ORDER BY exit_at
"""
rows = con.execute(query).fetchall()

for r in rows:
    t_id, exit_at, symbol, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    print(f"Date: {exit_at[:10]} | {symbol:<5} {d.get('side', 'N/A'):<5} | Strat: {d.get('strategy', 'N/A'):<16} | In: ${d.get('entry_price', 0):>7.2f} -> Out: ${d.get('exit_price', 0):>7.2f} | PnL: ${pnl:>8.2f} ({d.get('pnl_pct', 0):>+6.2f}%) | R: {str(d.get('r_multiple')):>5} | Reason: {d.get('exit_reason')}")

