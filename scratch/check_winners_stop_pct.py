import sqlite3
import json
import pandas as pd

conn = sqlite3.connect("data/alphadesk.db")
rows = conn.execute("SELECT symbol, pnl, payload FROM trades WHERE pnl >= 300").fetchall()
conn.close()

records = []
for r in rows:
    sym, pnl, p_str = r
    d = json.loads(p_str) if p_str else {}
    entry_p = float(d.get("entry_price") or 0.0)
    qty = float(d.get("qty") or 0.0)
    realized_r = d.get("r_multiple")
    try: realized_r = float(realized_r)
    except: realized_r = None
    
    stop_dist = 0.0
    if realized_r and realized_r != 0 and qty > 0:
        stop_dist = abs(pnl / (realized_r * qty))
    else:
        stop_dist = entry_p * 0.015
    
    stop_pct = (stop_dist / entry_p) * 100 if entry_p > 0 else 0
    records.append({
        "symbol": sym,
        "strategy": d.get("strategy"),
        "pnl": pnl,
        "entry_p": entry_p,
        "stop_dist": round(stop_dist, 2),
        "stop_pct": round(stop_pct, 2),
        "r": realized_r
    })

df = pd.DataFrame(records)
print("=== STOP DISTANCE % ON WINNERS >= $300 ===")
print(df.sort_values("pnl", ascending=False).to_string(index=False))
