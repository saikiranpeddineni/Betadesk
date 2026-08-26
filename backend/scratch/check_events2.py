import sqlite3
import pandas as pd
conn = sqlite3.connect("data/alphadesk.db")
df = pd.read_sql("SELECT ts, open, high, low, close, volume, vwap FROM market_data WHERE symbol='MU' AND ts LIKE '2026-07-02%'", conn)
print(df.head(40))
