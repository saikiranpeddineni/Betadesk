import sqlite3
import pandas as pd
import glob
import os

print("=== CHECKING BARS CACHE ===")
con_bars = sqlite3.connect("data/bars_cache.db")
df_bars = pd.read_sql_query("SELECT substr(ts, 1, 10) as day, count(distinct symbol) as num_symbols, count(*) as bar_count FROM bars GROUP BY day ORDER BY day DESC", con_bars)
print(f"Total days in bars_cache.db: {len(df_bars)}")
print(df_bars.head(40))

print("\n=== CHECKING TRADES IN ALPHADESK.DB ===")
con_alpha = sqlite3.connect("data/alphadesk.db")
df_trades = pd.read_sql_query("SELECT substr(exit_at, 1, 10) as day, count(*) as trade_count, sum(pnl) as net_pnl FROM trades GROUP BY day ORDER BY day DESC", con_alpha)
print(f"Total trading days in alphadesk.db trades: {len(df_trades)}")
print(df_trades)

print("\n=== CHECKING BACKTEST RUNS IN ALPHADESK.DB ===")
df_bt = pd.read_sql_query("SELECT count(*) as count FROM backtest_runs", con_alpha)
print(df_bt)

print("\n=== CHECKING SCRATCH CSV FILES ===")
csvs = glob.glob("scratch/*.csv")
for c in csvs:
    size = os.path.getsize(c)
    print(f"  {c} ({size:,} bytes)")
