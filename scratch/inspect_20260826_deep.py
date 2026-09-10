import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")

conn = sqlite3.connect("data/alphadesk.db")
rows = conn.execute("""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at LIKE '2026-08-26%'
ORDER BY exit_at
""").fetchall()
conn.close()

print(f"Total trades on 2026-08-26: {len(rows)}")
records = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    entry_at = d.get("entry_at")
    records.append({
        "id": t_id,
        "symbol": sym,
        "strategy": d.get("strategy"),
        "side": d.get("side"),
        "entry_at": entry_at,
        "exit_at": exit_at,
        "qty": d.get("qty"),
        "entry_p": d.get("entry_price"),
        "exit_p": d.get("exit_price"),
        "pnl": pnl,
        "r": d.get("r_multiple"),
        "exit_reason": d.get("exit_reason")
    })

df = pd.DataFrame(records)
print(df[["symbol", "strategy", "side", "entry_at", "exit_at", "entry_p", "exit_p", "qty", "pnl", "exit_reason"]].to_string())
print("\nTotal Base P&L on 2026-08-26:", df["pnl"].sum())
