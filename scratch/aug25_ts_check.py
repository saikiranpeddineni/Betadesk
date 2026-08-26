import sqlite3
import json
from datetime import datetime, timezone

# bars_cache stores ts in SECONDS? verify
con = sqlite3.connect('data/bars_cache.db')
cur = con.cursor()
cur.execute("SELECT MIN(ts), MAX(ts) FROM bars WHERE symbol='SPY' AND tf='1Min'")
lo, hi = cur.fetchone()
print("SPY 1Min ts raw:", lo, hi)
print("as sec:", datetime.fromtimestamp(lo, tz=timezone.utc), datetime.fromtimestamp(hi, tz=timezone.utc))
