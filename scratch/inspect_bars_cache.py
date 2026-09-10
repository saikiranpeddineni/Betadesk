import sqlite3
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
conn_b = sqlite3.connect("data/bars_cache.db")

# Distinct trading dates from SPY
df_spy = pd.read_sql_query("SELECT ts FROM bars WHERE tf='1Min' AND symbol='SPY' ORDER BY ts DESC", conn_b)
df_spy['ts_clean'] = df_spy['ts'].apply(lambda x: x // 1000 if x > 1e11 else x)
df_spy['dt'] = pd.to_datetime(df_spy['ts_clean'], unit='s', utc=True).dt.tz_convert(ET).dt.strftime('%Y-%m-%d')

distinct_dates = df_spy['dt'].unique().tolist()
distinct_dates.sort(reverse=True)
print(f"Distinct trading dates for SPY: {len(distinct_dates)}")
latest_30_sessions = distinct_dates[:30]
latest_30_sessions.sort()
print(f"Latest 30 trading dates ({len(latest_30_sessions)}):")
print(f"  From: {latest_30_sessions[0]} to {latest_30_sessions[-1]}")
print(latest_30_sessions)

# Check all traded symbols from alphadesk.db
conn_app = sqlite3.connect("data/alphadesk.db")
df_trades = pd.read_sql_query("SELECT DISTINCT symbol FROM trades", conn_app)
traded_symbols = df_trades["symbol"].tolist()
print(f"\nAll distinct traded symbols in live DB ({len(traded_symbols)} symbols):")
print(traded_symbols)

# Check all symbols in bars_cache.db
df_syms = pd.read_sql_query("SELECT symbol, COUNT(*) as cnt FROM bars WHERE tf='1Min' GROUP BY symbol ORDER BY cnt DESC", conn_b)
cache_symbols = df_syms['symbol'].tolist()
print(f"\nAll symbols in bars_cache.db ({len(cache_symbols)} symbols):")
print(cache_symbols)

# Cross reference tickers
tickers_to_test = [s for s in traded_symbols if s in cache_symbols]
print(f"\nTickers to backtest ({len(tickers_to_test)} symbols):")
print(tickers_to_test)
