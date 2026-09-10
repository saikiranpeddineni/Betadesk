import sqlite3, json
con = sqlite3.connect(r"data/alphadesk.db")
rows = con.execute("SELECT exit_at, symbol, pnl, payload FROM trades WHERE exit_at >= '2026-08-24' ORDER BY exit_at").fetchall()
print(f"AUG 24 TRADES: {len(rows)}  TOTAL PNL: {sum(x[2] for x in rows):.2f}")
for r in rows:
    print("=" * 100)
    d = json.loads(r[3])
    print(f"{r[1]}  pnl={r[2]:+.2f}  exit={r[0]}")
    for k, v in sorted(d.items()):
        if k not in ("id",):
            print(f"   {k}: {v}")
print()
print("=== BARS CACHE SCHEMA ===")
bc = sqlite3.connect(r"data/bars_cache.db")
for r in bc.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"):
    print(r)
