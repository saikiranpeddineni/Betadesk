import sqlite3
import json
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

con = sqlite3.connect("data/alphadesk.db")
query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-09-02' AND exit_at < '2026-09-03'
ORDER BY exit_at
"""
rows = con.execute(query).fetchall()
trades = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    d['id'] = t_id
    d['exit_at'] = exit_at
    d['symbol'] = sym
    d['pnl'] = pnl
    d['mode'] = mode
    trades.append(d)

df = pd.DataFrame(trades)
print(f"Total trades on 2026-09-02: {len(df)}")
print(f"Net PnL: ${df['pnl'].sum():,.2f}")

for idx, r in df.iterrows():
    entry_at = r.get('entry_at', '')
    pnl = r.get('pnl', 0)
    qty = r.get('qty', 0)
    entry_p = r.get('entry_price', 0)
    exit_p = r.get('exit_price', 0)
    r_mult = r.get('r_multiple', 'N/A')
    strat = r.get('strategy', '')
    reason = r.get('exit_reason', '')
    side = r.get('side', '')
    basis = entry_p * qty
    print(f"#{idx+1:02d} | {r['symbol']:<5} {side:<5} | {strat:<18} | ${entry_p:>7.2f} -> ${exit_p:>7.2f} | Basis: ${basis:>8.2f} | PnL: ${pnl:>8.2f} | R: {str(r_mult):>5} | {reason}")
