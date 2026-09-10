import sqlite3
import pandas as pd

con = sqlite3.connect('data/bars_cache.db')
cols = [c[1] for c in con.cursor().execute("PRAGMA table_info(bars)").fetchall()]
print("Bars columns:", cols)

symbols = con.cursor().execute("SELECT DISTINCT symbol FROM bars LIMIT 20").fetchall()
print("Sample symbols:", [s[0] for s in symbols])

sample_df = pd.read_sql_query("SELECT * FROM bars WHERE symbol = ? ORDER BY ts ASC LIMIT 5", con, params=[symbols[0][0]])
print("\nSample rows:")
print(sample_df)

