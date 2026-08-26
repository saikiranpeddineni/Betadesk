import sqlite3
import pandas as pd
import json
from app.config import get_settings

settings = get_settings()
conn = sqlite3.connect(settings.resolved_db_path)

trades = pd.read_sql_query("SELECT * FROM trades WHERE date(exit_at) = date('now')", conn)
print(f"Total trades today: {len(trades)}")

for idx, row in trades.iterrows():
    p = json.loads(row['payload'])
    print(f"{p['entry_at']} -> {p['exit_at']} | {p['symbol']} {p['side']} | PNL: {p['pnl']} | Strategy: {p['strategy']}")

conn.close()
