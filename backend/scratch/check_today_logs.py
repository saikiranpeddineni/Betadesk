import sqlite3
import pandas as pd

db_path = r"c:\Users\peddi\Desktop\Bots\Betadesk\backend\alphadesk.db"
conn = sqlite3.connect(db_path)

try:
    print("--- TRADES TODAY ---")
    trades = pd.read_sql_query("SELECT * FROM trades WHERE date(entry_at) = date('now')", conn)
    print(trades)
except Exception as e:
    print("Trades Error:", e)

try:
    print("--- APP LOGS TODAY ---")
    # let's see if there's a logs table
    tables = pd.read_sql_query("SELECT name FROM sqlite_master WHERE type='table'", conn)
    print("Tables:", tables['name'].tolist())
except Exception as e:
    print("Logs Error:", e)

conn.close()
