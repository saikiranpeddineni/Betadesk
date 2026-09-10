import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")

conn = sqlite3.connect("data/alphadesk.db")
target_dates = [
    "2026-09-08", "2026-09-03", "2026-09-02", "2026-09-01", "2026-08-31",
    "2026-08-27", "2026-08-26", "2026-08-25", "2026-08-24", "2026-08-21"
]

rows = conn.execute(f"""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE ({' OR '.join(f"exit_at LIKE '{d}%'" for d in target_dates)})
ORDER BY exit_at
""").fetchall()
conn.close()

records = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    if d.get("strategy") == "orb":
        entry_at = d.get("entry_at")
        dt_entry = None
        try:
            if "T" in entry_at:
                dt_entry = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
            else:
                dt_entry = datetime.strptime(entry_at, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except:
            pass
        
        sess = dt_entry.astimezone(ET).strftime("%Y-%m-%d") if dt_entry else exit_at[:10]
        entry_t = dt_entry.astimezone(ET).strftime("%H:%M:%S") if dt_entry else ""
        records.append({
            "session": sess,
            "symbol": sym,
            "entry_time": entry_t,
            "side": d.get("side"),
            "qty": d.get("qty"),
            "entry_p": d.get("entry_price"),
            "exit_p": d.get("exit_price"),
            "pnl": pnl,
            "r": d.get("r_multiple"),
            "exit_reason": d.get("exit_reason")
        })

df = pd.DataFrame(records)
print(f"Total ORB trades: {len(df)}")
print(f"ORB Total PnL: {df['pnl'].sum():.2f}")
print("\nORB by session:")
print(df.groupby("session")["pnl"].agg(["count", "sum"]).to_string())

print("\nLargest ORB losses:")
print(df.sort_values("pnl").head(15)[["session", "symbol", "entry_time", "pnl", "r", "exit_reason"]].to_string(index=False))
