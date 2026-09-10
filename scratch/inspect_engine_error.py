import sys
sys.path.insert(0, "backend")
import sqlite3
import pandas as pd
from app.indicators.ta import enrich

con = sqlite3.connect("data/bars_cache.db")
symbols = [r[0] for r in con.execute("SELECT DISTINCT symbol FROM bars").fetchall()]
print(f"Total symbols in cache: {len(symbols)}")

bad_symbols = []
for sym in symbols:
    df = pd.read_sql_query("SELECT * FROM bars WHERE symbol = ? ORDER BY ts DESC LIMIT 400", con, params=(sym,))
    if df.empty:
        continue
    # sort asc
    df = df.sort_values("ts")
    df["ts"] = pd.to_datetime(df["ts"])
    df = df.set_index("ts")
    for col in ["open", "high", "low", "close", "volume"]:
        if col in df.columns and df[col].dtype == object:
            print(f"Symbol {sym} has column {col} with object dtype!")
    try:
        enriched = enrich(df)
    except Exception as exc:
        print(f"ERROR on symbol {sym}: {exc}")
        bad_symbols.append((sym, str(exc)))

print(f"Bad symbols: {bad_symbols}")
con.close()
