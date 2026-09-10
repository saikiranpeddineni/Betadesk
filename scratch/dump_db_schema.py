import sqlite3

con = sqlite3.connect("data/alphadesk.db")
tables = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()

for t in tables:
    t_name = t[0]
    cols = [c[1] for c in con.execute(f"PRAGMA table_info({t_name})").fetchall()]
    count = con.execute(f"SELECT count(*) FROM {t_name}").fetchone()[0]
    print(f"Table: {t_name} ({count} rows) -> Columns: {cols}")
