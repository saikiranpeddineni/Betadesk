import sqlite3
from datetime import datetime, timezone

con = sqlite3.connect("data/bars_cache.db")
sample = con.execute("SELECT symbol, tf, ts, open, high, low, close, volume FROM bars WHERE tf='1Min' ORDER BY ts DESC LIMIT 5").fetchall()
for s in sample:
    print(s)
    ts = s[2]
    # Check if ts is in seconds, ms, or ns
    if ts > 1e11:  # ms or ns
        print("  ts is likely ms:", datetime.fromtimestamp(ts / 1000, tz=timezone.utc))
    else:
        print("  ts is in seconds:", datetime.fromtimestamp(ts, tz=timezone.utc))
