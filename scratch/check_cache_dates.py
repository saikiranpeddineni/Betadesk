import sqlite3
import pandas as pd
from datetime import datetime

con_cache = sqlite3.connect("data/bars_cache.db")
cur = con_cache.cursor()

# Check distinct dates in bars_cache.db
tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
print("Tables in bars_cache.db:", tables)

for t in tables:
    count = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    print(f"Table {t}: {count} rows")
    if count > 0:
        sample = cur.execute(f"SELECT ts FROM {t} ORDER BY ts ASC LIMIT 1").fetchone()[0]
        sample_max = cur.execute(f"SELECT ts FROM {t} ORDER BY ts DESC LIMIT 1").fetchone()[0]
        print(f"  Min ts: {sample} ({datetime.fromtimestamp(sample) if len(str(sample)) == 10 else sample})")
        print(f"  Max ts: {sample_max} ({datetime.fromtimestamp(sample_max) if len(str(sample_max)) == 10 else sample_max})")

# Check if 1Min bars exist for all 10 session dates
dates = ['2026-08-21', '2026-08-24', '2026-08-25', '2026-08-26', '2026-08-27', '2026-08-31', '2026-09-01', '2026-09-02', '2026-09-03', '2026-09-08']

# Check timestamps range for each date
for d in dates:
    dt = datetime.strptime(d, "%Y-%m-%d")
    s_start = int(dt.replace(hour=9, minute=30).timestamp())
    s_end = int(dt.replace(hour=16, minute=0).timestamp())
    c = cur.execute("SELECT COUNT(*) FROM bars WHERE tf='1Min' AND ts >= ? AND ts <= ?", (s_start, s_end)).fetchone()[0]
    print(f"Date {d}: {c} 1Min bars in cache")
