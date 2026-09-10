import sqlite3
import json
import pandas as pd

conn = sqlite3.connect("data/alphadesk.db")
rows = conn.execute("""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at LIKE '2026-09-09%'
ORDER BY exit_at
""").fetchall()
conn.close()

print(f"Total trades on 2026-09-09: {len(rows)}")
records = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    records.append({
        "symbol": sym,
        "strategy": d.get("strategy"),
        "side": d.get("side"),
        "entry_at": d.get("entry_at"),
        "exit_at": exit_at,
        "entry_price": d.get("entry_price"),
        "exit_price": d.get("exit_price"),
        "qty": d.get("qty"),
        "pnl": pnl,
        "r_multiple": d.get("r_multiple"),
        "stop_loss": d.get("stop_loss"),
        "exit_reason": d.get("exit_reason")
    })

df = pd.DataFrame(records)
print(df.to_string())
