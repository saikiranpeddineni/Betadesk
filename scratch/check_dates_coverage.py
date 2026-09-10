import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
con = sqlite3.connect("data/bars_cache.db")

rows = con.execute("""
SELECT substr(datetime(ts/1000, 'unixepoch'), 1, 10) as dt, count(*), count(DISTINCT symbol)
FROM bars 
WHERE tf='1Min'
GROUP BY dt
ORDER BY dt DESC
LIMIT 30
""").fetchall()

print(f"Distinct days in bars_cache.db (top 30):")
for r in rows:
    print(f"  Date: {r[0]} | Bars: {r[1]:>7d} | Symbols: {r[2]:>3d}")
