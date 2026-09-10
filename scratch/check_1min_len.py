import sqlite3

con = sqlite3.connect("data/bars_cache.db")
cur = con.cursor()

r = cur.execute("""
    SELECT length(cast(ts as text)) as len_ts, COUNT(*)
    FROM bars
    WHERE tf = '1Min'
    GROUP BY len_ts
""").fetchall()

print("1Min timestamp length distribution:")
for row in r:
    print(f"Length {row[0]}: {row[1]} rows")
