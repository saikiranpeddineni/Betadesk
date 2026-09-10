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
    adverse_pct = price_change_pct if side == "short" else -price_change_pct
    
    records.append({
        "id": t_id,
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
        "adverse_pct": round(adverse_pct, 2),
        "r": d.get("r_multiple"),
        "entry_reason": d.get("entry_reason"),
        "exit_reason": d.get("exit_reason")
    })

df = pd.DataFrame(records)

print(f"Total trades in database: {len(df)}")
# Filter for large losses (pnl <= -300)
large_losses = df[df["pnl"] <= -300.0].sort_values("pnl")
print(f"\n=== ALL TRADES WITH LOSS <= -$300 (Total count: {len(large_losses)}) ===")
cols = ["session", "symbol", "strategy", "side", "entry_et", "entry_p", "qty", "notional", "pnl", "adverse_pct", "r", "exit_reason"]
print(large_losses[cols].to_string(index=False))

total_lost_in_big_trades = large_losses["pnl"].sum()
total_lost_in_all_trades = df[df["pnl"] < 0]["pnl"].sum()
print(f"\nTotal capital lost in trades <= -$300: ${total_lost_in_big_trades:.2f}")
print(f"Total capital lost across ALL losing trades: ${total_lost_in_all_trades:.2f}")
print(f"Percentage of all losses from these {len(large_losses)} trades: {abs(total_lost_in_big_trades) / abs(total_lost_in_all_trades) * 100:.1f}%")

print("\n=== BREAKDOWN OF BIG LOSSES BY STRATEGY ===")
print(large_losses.groupby("strategy")["pnl"].agg(["count", "sum"]).sort_values("sum").to_string())

print("\n=== BREAKDOWN OF BIG LOSSES BY ADVERSE PRICE % ===")
print(f"Trades where adverse price move > 3.0%: {(large_losses['adverse_pct'] > 3.0).sum()}")
print(f"Trades where adverse price move was 2.0% - 3.0%: {((large_losses['adverse_pct'] >= 2.0) & (large_losses['adverse_pct'] <= 3.0)).sum()}")
print(f"Trades where adverse price move was 1.0% - 2.0%: {((large_losses['adverse_pct'] >= 1.0) & (large_losses['adverse_pct'] < 2.0)).sum()}")
print(f"Trades where adverse price move was < 1.0% (Oversized position): {(large_losses['adverse_pct'] < 1.0).sum()}")
