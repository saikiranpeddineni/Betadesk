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
    entry_t = dt_entry.astimezone(ET).time() if dt_entry else None
    
    records.append({
        "id": t_id,
        "session": sess,
        "symbol": sym,
        "strategy": d.get("strategy"),
        "side": d.get("side"),
        "entry_time": entry_t,
        "pnl": pnl,
        "r": d.get("r_multiple"),
        "exit_reason": d.get("exit_reason")
    })

df = pd.DataFrame(records)

print("=== TOTAL P&L BY STRATEGY ACROSS ALL 10 SESSIONS ===")
strat_summary = df.groupby("strategy").agg(
    trades=("pnl", "count"),
    wins=("pnl", lambda x: (x > 0).sum()),
    losses=("pnl", lambda x: (x < 0).sum()),
    total_pnl=("pnl", "sum"),
    avg_pnl=("pnl", "mean")
).reset_index()
strat_summary["win_rate"] = strat_summary["wins"] / strat_summary["trades"] * 100
print(strat_summary.sort_values("total_pnl", ascending=False).to_string(index=False))

print("\n=== TOTAL P&L BY TIME WINDOW ACROSS ALL 10 SESSIONS ===")
def time_bucket(t):
    if not t: return "unknown"
    if t < datetime.strptime("10:30", "%H:%M").time():
        return "09:30-10:30 (Morning Peak)"
    elif t < datetime.strptime("11:30", "%H:%M").time():
        return "10:30-11:30 (Late Morning)"
    elif t < datetime.strptime("14:00", "%H:%M").time():
        return "11:30-14:00 (Midday Lunch)"
    else:
        return "14:00-16:00 (Afternoon Close)"

df["bucket"] = df["entry_time"].apply(time_bucket)
bucket_summary = df.groupby("bucket").agg(
    trades=("pnl", "count"),
    wins=("pnl", lambda x: (x > 0).sum()),
    losses=("pnl", lambda x: (x < 0).sum()),
    total_pnl=("pnl", "sum"),
    avg_pnl=("pnl", "mean")
).reset_index()
bucket_summary["win_rate"] = bucket_summary["wins"] / bucket_summary["trades"] * 100
print(bucket_summary.to_string(index=False))

print("\n=== AUGUST 26 DEEP DIVE ===")
sub26 = df[df["session"] == "2026-08-26"]
print(sub26[["id", "symbol", "strategy", "bucket", "pnl", "exit_reason"]].to_string(index=False))
