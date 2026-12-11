"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
conn = sqlite3.connect(ROOT / "data" / "bars_cache.db")

# bars.ts is epoch SECONDS (see backend/app/data/store.py), not ms.
# Nov 5, 2026 session window in UTC (ET is UTC-5 that week).
start_ts = int(datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp())
end_ts = int(datetime(2026, 11, 6, tzinfo=timezone.utc).timestamp())
c = conn.cursor()
c.execute(
    "SELECT ts, open, high, low, close, volume FROM bars "
    "WHERE symbol='QQQ' AND ts >= ? AND ts < ? ORDER BY ts ASC",
    (start_ts, end_ts),
)
rows = c.fetchall()
df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
if not df.empty:
    df["dt_utc"] = pd.to_datetime(df["ts"], unit="s", utc=True)
    df["dt_et"] = df["dt_utc"].dt.tz_convert("America/New_York")
    df_nov5 = df[df["dt_et"].dt.strftime("%Y-%m-%d") == "2026-11-05"].sort_values("ts")
else:
    df_nov5 = df
print(f"Total QQQ bars on Nov 5: {len(df_nov5)}")
if not df_nov5.empty:
    print(df_nov5[["dt_et", "open", "high", "low", "close", "volume"]].head(20).to_string())
    print("...")
    print(df_nov5[df_nov5["dt_et"].dt.strftime("%H:%M") >= "10:00"].head(30).to_string())
    print("...")
    print(df_nov5[df_nov5["dt_et"].dt.strftime("%H:%M") >= "11:00"].head(30).to_string())
