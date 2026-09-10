import sqlite3
import os

dbs = [
    'data/alphadesk.db', 
    'backend/alphadesk.db', 
    'backend/data/alphadesk.db',
    'backend/app/data/alphadesk.db'
]

for db_path in dbs:
    if not os.path.exists(db_path):
        continue
    print(f"=== Checking {db_path} ===")
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    for t in tables:
        if any(k in t.lower() for k in ['trade', 'order', 'position', 'fill', 'signal', 'session']):
            count = cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"  Table {t}: {count} rows")
            if count > 0:
                cols = [d[0] for d in cur.execute(f"SELECT * FROM {t} LIMIT 1").description]
                date_cols = [c for c in cols if any(k in c.lower() for k in ['time', 'date', 'created', 'entry', 'exit', 'timestamp'])]
                print(f"    Columns: {cols}")
                latest = cur.execute(f"SELECT * FROM {t} ORDER BY rowid DESC LIMIT 3").fetchall()
                for row in latest:
                    print(f"    Row: {dict(zip(cols, row))}")
