import sqlite3, json
con = sqlite3.connect(r"data/alphadesk.db")
rows = con.execute("SELECT exit_at, symbol, pnl, mode FROM trades ORDER BY exit_at").fetchall()
print(f"total trades: {len(rows)}")
for r in rows[-15:]:
    print(r)
print("---- today (2026-08-25) ----")
todays = con.execute("SELECT exit_at, symbol, pnl, payload FROM trades WHERE exit_at >= '2026-08-25' ORDER BY exit_at").fetchall()
print(f"count: {len(todays)}  sum pnl: {sum(x[2] for x in todays):.2f}")
for r in todays:
    d = json.loads(r[3])
    print(json.dumps(d))
