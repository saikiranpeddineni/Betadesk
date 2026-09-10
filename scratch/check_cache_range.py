import sqlite3
import pandas as pd
from datetime import datetime, UTC

con_bars = sqlite3.connect("data/bars_cache.db")
sample = con_bars.execute("SELECT min(ts), max(ts), count(*) FROM bars").fetchone()
print("Min TS, Max TS, Count:", sample)

sample_rows = con_bars.execute("SELECT symbol, tf, ts, open, high, low, close, volume FROM bars LIMIT 10").fetchall()
for r in sample_rows:
    print(r)

# Check if ts is unix timestamp or iso string or float
try:
    min_ts_num = float(sample[0])
    max_ts_num = float(sample[1])
    # check if in seconds or ms
    if min_ts_num > 1e11:
        min_dt = datetime.fromtimestamp(min_ts_num / 1000.0, tz=UTC)
        max_dt = datetime.fromtimestamp(max_ts_num / 1000.0, tz=UTC)
    else:
        min_dt = datetime.fromtimestamp(min_ts_num, tz=UTC)
        max_dt = datetime.fromtimestamp(max_ts_num, tz=UTC)
    print(f"Date Range from numeric timestamps: {min_dt} to {max_dt}")
except Exception as e:
    print("Error parsing timestamp:", e)

# Also check how many symbols are in bars_cache.db
syms = [s[0] for s in con_bars.execute("SELECT distinct symbol FROM bars").fetchall()]
print(f"Distinct symbols in bars_cache.db: {len(syms)} ({syms[:20]})")
