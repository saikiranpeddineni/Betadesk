import sqlite3
from datetime import datetime

con = sqlite3.connect("data/bars_cache.db")
cur = con.cursor()

# Sample 10 rows
rows = cur.execute("SELECT symbol, tf, ts, open, high, low, close, volume FROM bars LIMIT 10").fetchall()
for r in rows:
    ts_val = r[2]
    # check length
    ts_len = len(str(ts_val))
    if ts_len == 13:
        dt = datetime.fromtimestamp(ts_val / 1000.0)
    elif ts_len == 10:
        dt = datetime.fromtimestamp(ts_val)
    else:
        dt = "unknown"
    print(f"Symbol: {r[0]} | TF: {r[1]} | TS: {ts_val} (len {ts_len}) -> {dt}")

# Check distinct dates in bars
print("\nChecking dates via SQL...")
sample_dates = cur.execute("""
    SELECT DISTINCT date(datetime(CASE WHEN length(cast(ts as text)) = 13 THEN ts/1000 ELSE ts END, 'unixepoch')) as dt, COUNT(*)
    FROM bars
    GROUP BY dt
    ORDER BY dt DESC
    LIMIT 20
""").fetchall()

for d in sample_dates:
    print(f"Bar Date: {d[0]} | Count: {d[1]}")
