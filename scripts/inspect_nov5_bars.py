import sqlite3
import pandas as pd
from datetime import datetime, timezone

conn = sqlite3.connect("data/bars_cache.db")

# Nov 5 2026: 09:30 ET is 14:30 UTC = 1762353000 approx (let's find exact ts range)
# Let's query by provider and symbol for QQQ and SPY
c = conn.cursor()
c.execute("SELECT min(ts), max(ts) FROM bars WHERE symbol='QQQ'")
row = c.fetchone()
print(f"QQQ ts range in db: {row}")

# Find ts corresponding to 2026-11-05
# Let's inspect some sample rows for QQQ
c.execute("SELECT ts, open, high, low, close, volume FROM bars WHERE symbol='QQQ' ORDER BY ts DESC LIMIT 390")
rows = c.fetchall()
df = pd.DataFrame(rows, columns=['ts', 'open', 'high', 'low', 'close', 'volume'])
# convert ts (ms) to UTC datetime
df['dt_utc'] = pd.to_datetime(df['ts'], unit='ms', utc=True)
df['dt_et'] = df['dt_utc'].dt.tz_convert('America/New_York')

# filter for 2026-11-05
df_nov5 = df[df['dt_et'].dt.strftime('%Y-%m-%d') == '2026-11-05'].sort_values('ts')
print(f"Total QQQ bars on Nov 5: {len(df_nov5)}")
if not df_nov5.empty:
    print(df_nov5[['dt_et', 'open', 'high', 'low', 'close', 'volume']].head(20).to_string())
    print("...")
    print(df_nov5[df_nov5['dt_et'].dt.strftime('%H:%M') >= '10:00'].head(30).to_string())
    print("...")
    print(df_nov5[df_nov5['dt_et'].dt.strftime('%H:%M') >= '11:00'].head(30).to_string())
