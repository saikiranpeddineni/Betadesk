import sqlite3
import pandas as pd
from zoneinfo import ZoneInfo

conn = sqlite3.connect('alphadesk.db')
df = pd.read_sql("SELECT symbol, ts, close FROM bars", conn)
df["ts"] = pd.to_datetime(df["ts"], unit='s', utc=True)
df = df.set_index("ts").sort_index()
df.index = df.index.tz_convert("America/New_York")

for d in ["2026-08-18", "2026-08-19", "2026-08-20"]:
    print(f"\n--- {d} ---")
    for sym in ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]:
        day_df = df[(df.index.date.astype(str) == d) & (df["symbol"] == sym)]
        if not day_df.empty:
            open_df = day_df.between_time("09:40", "09:45")
            close_df = day_df.between_time("15:50", "15:55")
            if not open_df.empty and not close_df.empty:
                open_px = float(open_df["close"].iloc[0])
                close_px = float(close_df["close"].iloc[-1])
                diff = close_px - open_px
                print(f"{sym}: 9:40={open_px:.2f}, 15:55={close_px:.2f}, Diff={diff:.2f}")
