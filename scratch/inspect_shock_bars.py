import sqlite3
import pandas as pd

con = sqlite3.connect('data/bars_cache.db')
for sym in ['SEI', 'QFIN']:
    df = pd.read_sql_query("SELECT * FROM bars WHERE symbol = ? AND ts LIKE '2026-09-08%' ORDER BY ts", con, params=(sym,))
    if df.empty:
        df = pd.read_sql_query("SELECT * FROM bars WHERE symbol = ? AND ts LIKE '2026-08-26%' ORDER BY ts", con, params=(sym,))
    print(f"=== Bars for {sym} (Total {len(df)}) ===")
    if not df.empty:
        print(df[['ts', 'open', 'high', 'low', 'close', 'volume']].head(20).to_string())
con.close()
