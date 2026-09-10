import sqlite3
import json
import pandas as pd

con = sqlite3.connect('data/alphadesk.db')
cur = con.cursor()
rows = cur.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades").fetchall()

trade_list = []
for r in rows:
    p = json.loads(r[5]) if r[5] else {}
    trade_list.append({
        "id": r[0],
        "exit_at": r[1],
        "symbol": r[2],
        "pnl": r[3],
        "mode": r[4],
        "strategy": p.get("strategy") or p.get("strategy_name") or "unknown",
        "side": p.get("side"),
        "entry_price": p.get("entry_price"),
        "exit_price": p.get("exit_price"),
        "exit_reason": p.get("exit_reason"),
    })

df = pd.DataFrame(trade_list)
print(f"Total trades in DB: {len(df)}")
if not df.empty:
    summary = df.groupby("strategy").agg(
        trades=("id", "count"),
        total_pnl=("pnl", "sum"),
        win_rate=("pnl", lambda s: (s > 0).mean() * 100),
        avg_pnl=("pnl", "mean"),
    ).reset_index()
    summary["profit_factor"] = df.groupby("strategy").apply(
        lambda g: (g[g["pnl"] > 0]["pnl"].sum() / abs(g[g["pnl"] < 0]["pnl"].sum())) if abs(g[g["pnl"] < 0]["pnl"].sum()) > 0 else float("nan"),
        include_groups=False
    ).values
    print(summary.sort_values(by="trades", ascending=False).to_string(index=False))

