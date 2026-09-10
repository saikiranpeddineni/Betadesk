import sqlite3

con = sqlite3.connect("data/bars_cache.db")
sample = con.execute("SELECT length(cast(ts as text)) as len_ts, count(*), min(ts), max(ts) FROM bars WHERE tf='1Min' GROUP BY len_ts").fetchall()
for s in sample:
    print(s)
