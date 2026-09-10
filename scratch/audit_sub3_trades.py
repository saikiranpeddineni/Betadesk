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
    entry_at = d.get("entry_at")
    dt_entry = None
    try:
        if "T" in entry_at:
            dt_entry = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
        else:
            dt_entry = datetime.strptime(entry_at, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
    except:
        pass
    
    sess = dt_entry.astimezone(ET).strftime("%Y-%m-%d") if dt_entry else exit_at[:10]
    entry_et = dt_entry.astimezone(ET).strftime("%H:%M:%S") if dt_entry else ""
    entry_p = float(d.get("entry_price") or 0.0)
    exit_p = float(d.get("exit_price") or 0.0)
    qty = float(d.get("qty") or 0.0)
    notional = entry_p * qty
    price_change_pct = ((exit_p - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
    side = d.get("side", "long").lower()
    gain_pct = price_change_pct if side == "long" else -price_change_pct
    
    records.append({
        "session": sess,
        "symbol": sym,
        "strategy": d.get("strategy"),
        "side": side,
        "entry_et": entry_et,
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
sub3 = df[df["entry_p"] < 3.0]

print(f"Total trades with entry_price < $3.00: {len(sub3)}")
print(f"Total Net P&L of sub-$3 trades: ${sub3['pnl'].sum():.2f}")

winners_sub3 = sub3[sub3["pnl"] > 0].sort_values("pnl", ascending=False)
losers_sub3 = sub3[sub3["pnl"] <= 0].sort_values("pnl")

print(f"\n=== ALL WINNING TRADES UNDER $3.00 (Count: {len(winners_sub3)}, Total Profit: ${winners_sub3['pnl'].sum():.2f}) ===")
if not winners_sub3.empty:
    cols = ["session", "symbol", "strategy", "side", "entry_et", "entry_p", "exit_p", "qty", "notional", "pnl", "gain_pct", "r", "exit_reason"]
    print(winners_sub3[cols].to_string(index=False))
else:
    print("NO WINNING TRADES FOUND UNDER $3.00!")

print(f"\n=== ALL LOSING TRADES UNDER $3.00 (Count: {len(losers_sub3)}, Total Losses: ${losers_sub3['pnl'].sum():.2f}) ===")
cols = ["session", "symbol", "strategy", "side", "entry_et", "entry_p", "exit_p", "qty", "notional", "pnl", "gain_pct", "r", "exit_reason"]
print(losers_sub3[cols].to_string(index=False))

print("\n" + "="*80)
print(f"GROSS PROFITS MADE UNDER $3.00: ${winners_sub3['pnl'].sum():.2f}")
print(f"GROSS LOSSES SUFFERED UNDER $3.00: ${losers_sub3['pnl'].sum():.2f}")
print(f"NET PROFIT/LOSS UNDER $3.00: ${sub3['pnl'].sum():.2f}")
print("="*80)

