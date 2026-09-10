import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")
conn = sqlite3.connect("data/alphadesk.db")

target_dates = [
    "2026-09-08", "2026-09-03", "2026-09-02", "2026-09-01", "2026-08-31",
    "2026-08-27", "2026-08-26", "2026-08-25", "2026-08-24", "2026-08-21"
]

query = f"""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE ({' OR '.join(f"exit_at LIKE '{d}%'" for d in target_dates)})
ORDER BY exit_at
"""
rows = conn.execute(query).fetchall()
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
print(f"Total trades in last 10 sessions: {len(df)}")
print(f"Total overall PnL in last 10 sessions: ${df['pnl'].sum():.2f}")

sub3 = df[df["entry_p"] < 3.0]
print(f"\nTotal trades under $3.00 in last 10 sessions: {len(sub3)}")

winners_sub3 = sub3[sub3["pnl"] > 0].sort_values("pnl", ascending=False)
losers_sub3 = sub3[sub3["pnl"] <= 0].sort_values("pnl")

print(f"\n=== ALL WINNING TRADES UNDER $3.00 (LAST 10 SESSIONS) ===")
print(f"Count: {len(winners_sub3)}, Total Gross Profit: ${winners_sub3['pnl'].sum():.2f}")
if not winners_sub3.empty:
    cols = ["session", "symbol", "strategy", "side", "entry_et", "entry_p", "exit_p", "qty", "notional", "pnl", "gain_pct", "r", "exit_reason"]
    print(winners_sub3[cols].to_string(index=False))
else:
    print("NO WINNERS UNDER $3.00!")

print(f"\n=== ALL LOSING TRADES UNDER $3.00 (LAST 10 SESSIONS) ===")
print(f"Count: {len(losers_sub3)}, Total Gross Loss: ${losers_sub3['pnl'].sum():.2f}")
cols = ["session", "symbol", "strategy", "side", "entry_et", "entry_p", "exit_p", "qty", "notional", "pnl", "gain_pct", "r", "exit_reason"]
print(losers_sub3[cols].to_string(index=False))

print("\n" + "="*80)
print(f"SUB-$3 GROSS PROFITS: ${winners_sub3['pnl'].sum():.2f}")
print(f"SUB-$3 GROSS LOSSES:  ${losers_sub3['pnl'].sum():.2f}")
print(f"SUB-$3 NET BALANCE:   ${sub3['pnl'].sum():.2f}")
print("="*80)

print("\n=== COMPLETE PRICE TIER BREAKDOWN (LAST 10 SESSIONS) ===")
df["tier"] = pd.cut(df["entry_p"], bins=[0, 3.0, 5.0, 15.0, 50.0, 100.0, 10000.0], labels=["<$3", "$3-$5", "$5-$15", "$15-$50", "$50-$100", ">$100"])
tier_summary = df.groupby("tier").agg(
    trades=("pnl", "count"),
    wins=("pnl", lambda x: (x > 0).sum()),
    losses=("pnl", lambda x: (x < 0).sum()),
    gross_win=("pnl", lambda x: x[x > 0].sum()),
    gross_loss=("pnl", lambda x: x[x < 0].sum()),
    net_pnl=("pnl", "sum")
).reset_index()
tier_summary["win_rate"] = (tier_summary["wins"] / tier_summary["trades"] * 100).round(1)
print(tier_summary.to_string(index=False))
