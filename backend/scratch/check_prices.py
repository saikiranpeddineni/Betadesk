import sqlite3
import pandas as pd

conn = sqlite3.connect("alphadesk.db")
df = pd.read_sql("SELECT * FROM bars WHERE symbol='SPY'", conn)
df["ts"] = pd.to_datetime(df["ts"], utc=True)
df = df.set_index("ts").sort_index()

# Convert to ET
df.index = df.index.tz_convert("America/New_York")

for d in ["2026-08-18", "2026-08-19", "2026-08-20"]:
    day_df = df[df.index.date.astype(str) == d]
    if not day_df.empty:
        open_price = day_df.between_time("09:30", "09:40")["close"].iloc[-1]
        close_price = day_df.between_time("15:50", "16:00")["close"].iloc[0]
        print(f"{d}: 9:40={open_price}, 15:50={close_price}, Diff={close_price - open_price}")

