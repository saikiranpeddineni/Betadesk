import sqlite3

con = sqlite3.connect('data/bars_cache.db')
con.row_factory = sqlite3.Row
cur = con.cursor()
cur.execute("PRAGMA table_info(bars)")
print("cols:", [r[1] for r in cur.fetchall()])
cur.execute("SELECT DISTINCT symbol FROM bars LIMIT 50")
print("symbols:", [r[0] for r in cur.fetchall()])
cur.execute("SELECT symbol, tf, COUNT(*) n, MIN(ts), MAX(ts) FROM bars GROUP BY symbol, tf ORDER BY symbol LIMIT 60")
for r in cur.fetchall():
    import datetime
    lo = datetime.datetime.utcfromtimestamp(r['MIN(ts)']/1000)
    hi = datetime.datetime.utcfromtimestamp(r['MAX(ts)']/1000)
    print(f"{r['symbol']:8s} {r['tf']:4s} n={r['n']:6d} {lo} .. {hi}")
