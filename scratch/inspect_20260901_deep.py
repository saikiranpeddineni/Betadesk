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
WHERE exit_at LIKE '2026-09-01%'
ORDER BY exit_at
""").fetchall()
conn.close()

print(f"Total trades on 2026-09-01: {len(rows)}")
records = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    entry_at = d.get("entry_at")
    dt_entry = None
    try:
        if "T" in entry_at:
            dt_entry = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
        else:
            dt_entry = datetime.strptime(entry_at, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
    except:
        pass
    
    entry_et = dt_entry.astimezone(ET).strftime("%H:%M:%S") if dt_entry else ""
    exit_et = exit_at[11:19]
    records.append({
        "id": t_id,
        "symbol": sym,
        "strategy": d.get("strategy"),
        "side": d.get("side"),
        "entry_et": entry_et,
        "exit_et": exit_et,
        "qty": d.get("qty"),
        "entry_p": d.get("entry_price"),
        "exit_p": d.get("exit_price"),
        "pnl": pnl,
        "r": d.get("r_multiple"),
        "exit_reason": d.get("exit_reason")
    })

df = pd.DataFrame(records)
print("=== BASE CODE TRADES ON 2026-09-01 ===")
print(df[["symbol", "strategy", "side", "entry_et", "exit_et", "entry_p", "exit_p", "qty", "pnl", "exit_reason"]].to_string())
print("\nTotal Base P&L on 2026-09-01:", df["pnl"].sum())
print("Winners count:", (df["pnl"] > 0).sum(), "Total win $:", df[df["pnl"] > 0]["pnl"].sum())
print("Losers count:", (df["pnl"] < 0).sum(), "Total loss $:", df[df["pnl"] < 0]["pnl"].sum())
