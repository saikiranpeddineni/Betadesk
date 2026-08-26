import sqlite3
import pandas as pd

conn = sqlite3.connect('alphadesk.db')
df = pd.read_sql("SELECT ts, close FROM bars WHERE symbol='QQQ' LIMIT 5", conn)
print("QQQ first 5 rows:")
print(df)
