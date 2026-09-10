import sqlite3
import pandas as pd
from datetime import datetime, timezone

con = sqlite3.connect("data/bars_cache.db")
print("Distinct timeframes in bars_cache.db:")
print(con.execute("SELECT tf, count(*) FROM bars GROUP BY tf").fetchall())

print("\nDistinct symbols count in bars_cache.db:")
print(con.execute("SELECT count(DISTINCT symbol) FROM bars").fetchone()[0])

print("\nTimestamp range for 1Min bars in bars_cache.db:")
min_ts, max_ts = con.execute("SELECT min(ts), max(ts) FROM bars WHERE tf='1Min'").fetchone()
if min_ts and max_ts:
    dt_min = datetime.fromtimestamp(min_ts, tz=timezone.utc)
    dt_max = datetime.fromtimestamp(max_ts, tz=timezone.utc)
    print(f"  Min ts: {min_ts} ({dt_min.isoformat()})")
    print(f"  Max ts: {max_ts} ({dt_max.isoformat()})")
    count_1m = con.execute("SELECT count(*) FROM bars WHERE tf='1Min'").fetchone()[0]
    print(f"  Total 1Min bars: {count_1m}")

print("\nSample 1Min bar:")
print(con.execute("SELECT * FROM bars WHERE tf='1Min' ORDER BY ts DESC LIMIT 3").fetchall())
