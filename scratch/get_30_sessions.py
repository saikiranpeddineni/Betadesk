import sqlite3
import pandas as pd
from datetime import datetime, UTC

con = sqlite3.connect("data/bars_cache.db")
# Find distinct trading days
bars = con.execute("SELECT DISTINCT ts FROM bars WHERE tf='1Min'").fetchall()
dates = set()
for b in bars:
    ts = b[0]
    try:
        if ts > 1e12:
            dt = datetime.fromtimestamp(ts / 1000.0, tz=UTC)
        else:
            dt = datetime.fromtimestamp(ts, tz=UTC)
        dates.add(dt.strftime("%Y-%m-%d"))
    except Exception:
        pass

sorted_dates = sorted(dates)
print(f"Total distinct dates with 1Min bars: {len(sorted_dates)}")
print("Last 35 dates:")
for d in sorted_dates[-35:]:
    print(f"  {d}")

# Check 30 sessions window:
last_30_dates = sorted_dates[-30:] if len(sorted_dates) >= 30 else sorted_dates
print(f"\n30-Session Window: {last_30_dates[0]} to {last_30_dates[-1]} ({len(last_30_dates)} trading sessions)")
