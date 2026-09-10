import sqlite3
from datetime import datetime, timezone

con = sqlite3.connect("data/bars_cache.db")
print("For length 10 (seconds):")
min_s, max_s = 1781179200, 1788458580
print("Min:", datetime.fromtimestamp(min_s, tz=timezone.utc))
print("Max:", datetime.fromtimestamp(max_s, tz=timezone.utc))

rows = con.execute("""
SELECT substr(datetime(ts, 'unixepoch'), 1, 10) as dt, count(*), count(DISTINCT symbol)
FROM bars 
WHERE tf='1Min' AND length(cast(ts as text)) = 10
GROUP BY dt
ORDER BY dt DESC
LIMIT 30
""").fetchall()
for r in rows:
    print(f"  Date: {r[0]} | Bars: {r[1]:>7d} | Symbols: {r[2]:>3d}")
