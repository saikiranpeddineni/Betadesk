import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")
conn = sqlite3.connect("data/alphadesk.db")

rows = conn.execute("""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
ORDER BY exit_at
""").fetchall()
conn.close()

records = []
for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    entry_p = float(d.get("entry_price") or 0.0)
    exit_p = float(d.get("exit_price") or 0.0)
    qty = float(d.get("qty") or 0.0)
    notional = entry_p * qty
    price_change_pct = ((exit_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
    side = d.get("side", "long").lower()
    gain_pct = price_change_pct if side == "long" else -price_change_pct
    
    records.append({
        "session": exit_at[:10],
        "symbol": sym,
        "strategy": d.get("strategy"),
        "side": side,
        "entry_p": entry_p,
        "exit_p": exit_p,
        "qty": qty,
        "notional": round(notional, 2),
        "pnl": round(pnl, 2),
        "gain_pct": round(gain_pct, 2),
        "r": d.get("r_multiple"),
        "exit_reason": d.get("exit_reason")
    })

df = pd.DataFrame(records)
sub3_5 = df[(df["entry_p"] >= 3.0) & (df["entry_p"] < 5.0)]

print(f"Total trades between $3.00 and $5.00: {len(sub3_5)}")
print(f"Total Net P&L of $3-$5 trades: ${sub3_5['pnl'].sum():.2f}")

winners = sub3_5[sub3_5["pnl"] > 0].sort_values("pnl", ascending=False)
losers = sub3_5[sub3_5["pnl"] <= 0].sort_values("pnl")

print(f"\n=== WINNERS BETWEEN $3.00 AND $5.00 (Count: {len(winners)}, Total Profit: ${winners['pnl'].sum():.2f}) ===")
cols = ["session", "symbol", "strategy", "side", "entry_p", "exit_p", "qty", "notional", "pnl", "gain_pct", "r", "exit_reason"]
print(winners[cols].to_string(index=False))

print(f"\n=== LOSERS BETWEEN $3.00 AND $5.00 (Count: {len(losers)}, Total Losses: ${losers['pnl'].sum():.2f}) ===")
print(losers[cols].to_string(index=False))
