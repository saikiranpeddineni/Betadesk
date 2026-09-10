import asyncio
import os
import json
import sqlite3
import pandas as pd
from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

con_alpha = sqlite3.connect("data/alphadesk.db")
con_bars = sqlite3.connect("data/bars_cache.db")

# Load trades from 2026-08-31
trades_raw = con_alpha.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at >= '2026-08-31' ORDER BY exit_at").fetchall()
trades = []
for r in trades_raw:
    d = json.loads(r[5]) if r[5] else {}
    d["db_id"] = r[0]
    d["exit_at"] = r[1]
    d["symbol"] = r[2]
    d["pnl"] = r[3]
    d["mode"] = r[4]
    trades.append(d)

df_trades = pd.DataFrame(trades)

# Check what symbols we traded
symbols = df_trades["symbol"].unique().tolist()

# Group into campaigns
grouped = {}
for t in trades:
    key = (t["symbol"], t.get("side"), t.get("strategy"), t.get("entry_at"))
    if key not in grouped:
        grouped[key] = []
    grouped[key].append(t)

print("=== CHECKING BARS COVERAGE FOR 2026-08-31 ===")
for sym in symbols:
    count = con_bars.execute("SELECT count(*) FROM bars WHERE symbol = ? AND ts >= '2026-08-31'", (sym,)).fetchone()[0]
    print(f"Symbol: {sym:<6} -> {count} bars in bars_cache.db")

