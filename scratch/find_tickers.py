import sqlite3
import pandas as pd
import glob
import os

print("=== CHECKING ALL DATABASES FOR TRADED TICKERS ===")
for db_file in glob.glob("data/*.db"):
    print(f"\nDatabase: {db_file}")
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in cursor.fetchall()]
    print(f"  Tables: {tables}")
    for tbl in tables:
        if "trade" in tbl.lower() or "order" in tbl.lower() or "position" in tbl.lower():
            try:
                df = pd.read_sql_query(f"SELECT * FROM {tbl}", conn)
                print(f"  Table '{tbl}': {len(df)} rows")
                if "symbol" in df.columns:
                    syms = df["symbol"].dropna().unique().tolist()
                    print(f"    Symbols ({len(syms)}): {syms[:20]}")
                if "created_at" in df.columns or "timestamp" in df.columns or "entry_time" in df.columns:
                    col = [c for c in ["created_at", "timestamp", "entry_time", "time", "exit_time"] if c in df.columns][0]
                    print(f"    Date range in {tbl}: {df[col].min()} to {df[col].max()}")
            except Exception as e:
                print(f"    Error reading {tbl}: {e}")

# Check bars_cache.db distinct trading sessions
conn_b = sqlite3.connect("data/bars_cache.db")
df_ts = pd.read_sql_query("SELECT DISTINCT substr(timestamp, 1, 10) as dt FROM minute_bars ORDER BY dt DESC", conn_b)
print(f"\nDistinct dates in minute_bars ({len(df_ts)} dates):")
print(df_ts.head(35)["dt"].tolist())
