import sqlite3
import json
import pandas as pd

con = sqlite3.connect('data/alphadesk.db')
rows = con.cursor().execute("SELECT exit_at, symbol, pnl, payload FROM trades WHERE exit_at IS NOT NULL").fetchall()

trade_list = []
for r in rows:
    p = json.loads(r[3]) if r[3] else {}
    trade_list.append({
        "date": str(r[0])[:10],
        "symbol": r[1],
        "pnl": r[2],
        "strategy": p.get("strategy") or "unknown",
        "entry_time": p.get("entry_time") or p.get("entered_at"),
        "exit_time": str(r[0]),
    })

df = pd.DataFrame(trade_list)
dates = sorted(df['date'].unique())
print(f"Total historical sessions in DB: {len(dates)}")
last_10_dates = dates[-10:]
print(f"Last 10 sessions: {last_10_dates}")

df_10 = df[df['date'].isin(last_10_dates)]
tickers_in_10 = sorted(df_10['symbol'].unique())
print(f"\nTotal trades in last 10 sessions: {len(df_10)}")
print(f"Distinct tickers in last 10 sessions ({len(tickers_in_10)}): {tickers_in_10}")

# All distinct tickers in the entire DB:
all_tickers = sorted(df['symbol'].unique())
print(f"\nAll distinct tickers in DB ({len(all_tickers)}): {all_tickers}")
