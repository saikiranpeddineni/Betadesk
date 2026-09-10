import sqlite3
import json
import pandas as pd

conn = sqlite3.connect("data/alphadesk.db")
rows = conn.execute("SELECT id, symbol, pnl, payload FROM trades").fetchall()
conn.close()

records = []
for r in rows:
    t_id, sym, pnl, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    entry_p = float(d.get("entry_price") or 0.0)
    qty = float(d.get("qty") or 0.0)
    records.append({
        "symbol": sym,
        "strategy": d.get("strategy"),
        "entry_p": entry_p,
        "qty": qty,
        "notional": entry_p * qty,
        "pnl": pnl
    })

df = pd.DataFrame(records)
print("=== PnL BY PRICE TIER ===")
df["tier"] = pd.cut(df["entry_p"], bins=[0, 3.0, 5.0, 15.0, 50.0, 100.0, 10000.0], labels=["<$3", "$3-$5", "$5-$15", "$15-$50", "$50-$100", ">$100"])
print(df.groupby("tier")["pnl"].agg(["count", "sum", "mean", lambda x: (x > 0).sum() / len(x) * 100]).to_string())
