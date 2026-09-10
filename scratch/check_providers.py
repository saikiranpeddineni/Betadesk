import sqlite3
con = sqlite3.connect("data/bars_cache.db")
providers = [r[0] for r in con.execute("SELECT DISTINCT provider FROM bars").fetchall()]
print("Providers:", providers)
