import sqlite3
import pandas as pd

conn = sqlite3.connect('data/alphadesk.db')
df_eq = pd.read_sql_query("SELECT * FROM equity_snapshots WHERE ts LIKE '2026-09-08%' ORDER BY ts ASC", conn)
print(f"Total snapshots for 2026-09-08: {len(df_eq)}")
if len(df_eq) > 0:
    first_eq = df_eq.iloc[0]['equity']
    last_eq = df_eq.iloc[-1]['equity']
    min_eq = df_eq['equity'].min()
    max_eq = df_eq['equity'].max()
    print(f"Start equity: ${first_eq:,.2f} at {df_eq.iloc[0]['ts']}")
    print(f"End equity: ${last_eq:,.2f} at {df_eq.iloc[-1]['ts']}")
    print(f"Min equity: ${min_eq:,.2f}")
    print(f"Max equity: ${max_eq:,.2f}")
    print(f"Day equity change: ${last_eq - first_eq:,.2f}")
    print(f"Peak giveback: ${last_eq - max_eq:,.2f}")
