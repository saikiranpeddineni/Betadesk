import json
import sqlite3
import pandas as pd

con = sqlite3.connect("data/alphadesk.db")

query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-24' 
ORDER BY exit_at
"""
rows = con.execute(query).fetchall()

trades = []
for r in rows:
    t_id, exit_at, symbol, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    d["id"] = t_id
    d["exit_at"] = exit_at
    d["session_date"] = exit_at[:10]
    d["symbol"] = symbol
    d["pnl"] = pnl
    d["mode"] = mode
    trades.append(d)

df = pd.DataFrame(trades)

# Stop losses
stop_losses = df[df["exit_reason"] == "stop_loss"]
print(f"Total Stop Loss Exits across 5 sessions: {len(stop_losses)}")
print(f"Total Stop Loss PnL: ${stop_losses['pnl'].sum():,.2f}")
print(f"Average Stop Loss: ${stop_losses['pnl'].mean():,.2f}")
print(f"Stop Loss PnL % range: {stop_losses['pnl_pct'].min():.2f}% to {stop_losses['pnl_pct'].max():.2f}% (Mean: {stop_losses['pnl_pct'].mean():.2f}%)")

print("\nAll Stop Loss Exits sorted by date:")
for idx, r in stop_losses.iterrows():
    p = r.get('pnl', 0)
    pct = r.get('pnl_pct', 0)
    strat = r.get('strategy', 'N/A')
    sym = r.get('symbol', 'N/A')
    d = r.get('session_date', 'N/A')
    print(f"  {d} | {sym:<5} | {strat:<16} | PnL: ${p:>8.2f} ({pct:>+6.2f}%)")

