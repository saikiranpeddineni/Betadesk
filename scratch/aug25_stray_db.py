import sqlite3

for db in ("backend/data/alphadesk.db", "backend/alphadesk.db"):
    print("==", db)
    try:
        con = sqlite3.connect(db)
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        print("tables:", tables)
        if "trades" in tables:
            rows = con.execute("SELECT exit_at, symbol, pnl, mode FROM trades ORDER BY exit_at DESC LIMIT 25").fetchall()
            for r in rows:
                print(r)
        con.close()
    except Exception as e:
        print("err:", e)
