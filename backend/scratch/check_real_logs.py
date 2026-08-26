import sqlite3
import pandas as pd
from app.config import get_settings

settings = get_settings()
print(f"DB Path: {settings.resolved_db_path}")

try:
    conn = sqlite3.connect(settings.resolved_db_path)
    trades = pd.read_sql_query("SELECT * FROM trades WHERE date(exit_at) = date('now')", conn)
    print("--- TRADES EXITED TODAY ---")
    print(trades)
    
    # check orders too
    orders = pd.read_sql_query("SELECT * FROM orders WHERE date(ts) = date('now')", conn)
    print(f"--- ORDERS PLACED TODAY: {len(orders)} ---")
    
    conn.close()
except Exception as e:
    print("Error:", e)
