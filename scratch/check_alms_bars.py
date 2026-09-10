import sqlite3
import pandas as pd
from datetime import datetime, timezone, time
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")
con_cache = sqlite3.connect("data/bars_cache.db")

dt_day = datetime.strptime("2026-09-01", "%Y-%m-%d").date()
start_dt = datetime.combine(dt_day, time(9, 30), tzinfo=ET)
end_dt = datetime.combine(dt_day, time(16, 0), tzinfo=ET)
start_s = int(start_dt.timestamp())
end_s = int(end_dt.timestamp())
start_ms = start_s * 1000
end_ms = end_s * 1000

rows_c = con_cache.execute("""
    SELECT ts, open, high, low, close, volume 
    FROM bars 
    WHERE provider = 'alpaca' AND symbol = 'ALMS' AND tf = '1Min'
      AND ((ts >= ? AND ts <= ?) OR (ts >= ? AND ts <= ?))
    ORDER BY ts
""", (start_s, end_s, start_ms, end_ms)).fetchall()

cleaned = []
for r in rows_c:
    ts_val = r[0]
    ts_sec = ts_val / 1000.0 if len(str(ts_val)) == 13 else float(ts_val)
    cleaned.append((datetime.fromtimestamp(ts_sec, tz=timezone.utc).astimezone(ET).strftime("%H:%M:%S"), r[1], r[2], r[3], r[4], r[5]))

df = pd.DataFrame(cleaned, columns=["time", "open", "high", "low", "close", "volume"])
print("ALMS 1-min bars on 2026-09-01:")
print(f"Total bars: {len(df)}")
print("Entry at 09:59 ET: price ~10.24")
print(df.head(20).to_string(index=False))
print("...")
print(df.tail(20).to_string(index=False))
