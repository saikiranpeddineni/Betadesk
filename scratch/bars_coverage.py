import sqlite3
from datetime import datetime, UTC
bc = sqlite3.connect(r"data/bars_cache.db")
syms = ["AMD", "MU", "TSLA", "NVDA", "AAPL", "LUNR"]
for s in syms:
    rows = bc.execute(
        "SELECT tf, COUNT(*), MIN(ts), MAX(ts) FROM bars WHERE symbol=? GROUP BY tf", (s,)
    ).fetchall()
    print(s)
    for tf, n, lo, hi in rows:
        lo_d = datetime.fromtimestamp(lo / 1000 if lo > 1e12 else lo, tz=UTC)
        hi_d = datetime.fromtimestamp(hi / 1000 if hi > 1e12 else hi, tz=UTC)
        print(f"   tf={tf} n={n} {lo_d} -> {hi_d}")
# sample one row to see ts units
r = bc.execute("SELECT provider, symbol, tf, ts FROM bars WHERE symbol='MU' LIMIT 3").fetchall()
print("sample:", r)
