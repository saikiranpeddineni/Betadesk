import json
import sqlite3
import pandas as pd
from datetime import datetime

con = sqlite3.connect("data/alphadesk.db")

query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-24' 
ORDER BY exit_at
"""
rows = con.execute(query).fetchall()

trades = []
for r in rows:
    t_id, exit_at, symbol, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    d["id"] = t_id
    d["exit_at"] = exit_at
    d["session_date"] = exit_at[:10]
    d["symbol"] = symbol
    d["pnl"] = pnl
    d["mode"] = mode
    trades.append(d)

df = pd.DataFrame(trades)

# Print detailed trade list per session
for s_date, grp in df.groupby("session_date"):
    print(f"\n================================================================================")
    print(f"SESSION: {s_date} ({len(grp)} trade exits | Net PnL: ${grp['pnl'].sum():,.2f})")
    print(f"================================================================================")
    for idx, (_, row) in enumerate(grp.iterrows()):
        entry_at = row.get('entry_at', 'N/A')
        entry_p = row.get('entry_price', 0.0)
        exit_p = row.get('exit_price', 0.0)
        qty = row.get('qty', 0.0)
        side = row.get('side', 'N/A')
        strat = row.get('strategy', 'N/A')
        pnl = row.get('pnl', 0.0)
        pnl_pct = row.get('pnl_pct', 0.0)
        r_mult = row.get('r_multiple', 'N/A')
        reason = row.get('exit_reason', 'N/A')
        basis = entry_p * qty
        
        dur_str = "N/A"
        try:
            t_in = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
            t_out = datetime.fromisoformat(row['exit_at'].replace("Z", "+00:00"))
            dur_mins = (t_out - t_in).total_seconds() / 60.0
            dur_str = f"{dur_mins:.1f}m"
        except Exception:
            pass
            
        print(f"#{idx+1:02d} | {row['symbol']:<5} {side:<5} | {strat:<17} | Basis: ${basis:>8.2f} (Qty: {qty:>5.0f}) | ${entry_p:>7.2f} -> ${exit_p:>7.2f} | Dur: {dur_str:>6} | PnL: ${pnl:>8.2f} ({pnl_pct:>+6.2f}%) | R: {str(r_mult):>5} | {reason}")

