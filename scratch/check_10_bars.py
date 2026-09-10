import sqlite3
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
con_db = sqlite3.connect("data/alphadesk.db")
con_cache = sqlite3.connect("data/bars_cache.db")

# Distinct dates
trade_dates = [r[0] for r in con_db.execute("SELECT DISTINCT substr(exit_at, 1, 10) FROM trades ORDER BY substr(exit_at, 1, 10) DESC").fetchall() if r[0] != '2026-07-07'][:10]
print("10 Sessions:", trade_dates)

missing_bars = []
total_checked = 0

for d in trade_dates:
    trades = con_db.execute(f"SELECT DISTINCT symbol FROM trades WHERE exit_at LIKE '{d}%'").fetchall()
    dt_day = datetime.strptime(d, "%Y-%m-%d").date()
    start_dt = datetime.combine(dt_day, datetime.strptime("09:30", "%H:%M").time(), tzinfo=ET)
    end_dt = datetime.combine(dt_day, datetime.strptime("16:00", "%H:%M").time(), tzinfo=ET)
    start_s = int(start_dt.timestamp())
    end_s = int(end_dt.timestamp())
    
    for sym_row in trades:
        sym = sym_row[0].upper()
        total_checked += 1
        cnt = con_cache.execute("""
            SELECT COUNT(*) FROM bars 
            WHERE symbol = ? AND tf = '1Min' 
              AND (CASE WHEN length(cast(ts as text)) = 13 THEN ts/1000 ELSE ts END) >= ?
              AND (CASE WHEN length(cast(ts as text)) = 13 THEN ts/1000 ELSE ts END) <= ?
        """, (sym, start_s, end_s)).fetchone()[0]
        if cnt < 10:
            missing_bars.append((d, sym, cnt))

print(f"Total symbol-days checked: {total_checked}")
print(f"Missing symbol-days (< 10 bars): {len(missing_bars)}")
if missing_bars:
    print("Sample missing:", missing_bars[:10])
