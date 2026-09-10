import sqlite3

con = sqlite3.connect("data/bars_cache.db")
cur = con.cursor()
indexes = cur.execute("PRAGMA index_list(bars)").fetchall()
print("Indexes on bars:", indexes)
schema = cur.execute("SELECT sql FROM sqlite_master WHERE name='bars'").fetchone()[0]
print("Table definition:\n", schema)
