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

# Group into campaigns per session
grouped = {}
for t in trades:
    key = (t["session_date"], t["symbol"], t.get("side"), t.get("strategy"), t.get("entry_at"))
    if key not in grouped:
        grouped[key] = []
    grouped[key].append(t)

campaigns = []
for (s_date, sym, side, strat, entry_at), exits in grouped.items():
    total_qty = sum(e.get("qty", 0) for e in exits)
    total_pnl = sum(e.get("pnl", 0) for e in exits)
    entry_p = exits[0].get("entry_price", 0)
    basis = total_qty * entry_p
    pnl_pct = (total_pnl / basis * 100) if basis != 0 else 0
    reasons = [e.get("exit_reason", "") for e in exits]
    
    # Check if this campaign was affected by specific flaws
    has_1r_bank = any("Banked +50% at +1R" in r for r in reasons)
    has_2r_scale = any("Scaled out 50% at 2R" in r for r in reasons)
    has_eod_exit = any("End of day exit" in r for r in reasons)
    has_noise_stop = any("stop_loss" in r and abs(e.get("pnl_pct", 0)) < 1.8 for e in exits)
    is_premarket_orphan = (strat == "engine" or entry_at.endswith("11:00:00.486398Z"))
    
    campaigns.append({
        "session_date": s_date,
        "symbol": sym,
        "side": side,
        "strategy": strat,
        "entry_at": entry_at,
        "entry_p": entry_p,
        "qty": total_qty,
        "basis": basis,
        "exits": len(exits),
        "realized_pnl": total_pnl,
        "pnl_pct": pnl_pct,
        "has_1r_bank": has_1r_bank,
        "has_2r_scale": has_2r_scale,
        "has_eod_exit": has_eod_exit,
        "has_noise_stop": has_noise_stop,
        "is_premarket_orphan": is_premarket_orphan,
        "reasons": " -> ".join(reasons)
    })

df_c = pd.DataFrame(campaigns)

print("================================================================================")
print("             5-SESSION STRUCTURAL COMPARISON & EVIDENCE SYNTHESIS")
print("================================================================================")

# 1. Compare EOD Full-Hold Campaigns vs Premature 1R-Banked Campaigns
eod_camps = df_c[df_c["has_eod_exit"]]
bank_camps = df_c[df_c["has_1r_bank"]]

print(f"\n1. THE 'RUNNER RETENTION' PROOF (EOD Exits vs 1R Banked Exits):")
print(f"   EOD Full-Hold Positions ({len(eod_camps)} positions):")
print(f"     Total Net PnL: ${eod_camps['realized_pnl'].sum():,.2f}")
print(f"     Average PnL per Position: ${eod_camps['realized_pnl'].mean():,.2f}")
print(f"     Average Return per Position: {eod_camps['pnl_pct'].mean():+.2f}%")
print(f"     Positions: {', '.join([f'{r.symbol} ({r.session_date}: ${r.realized_pnl:.0f})' for _, r in eod_camps.iterrows()])}")

print(f"\n   1R-Banked Positions ({len(bank_camps)} positions):")
print(f"     Total Net PnL: ${bank_camps['realized_pnl'].sum():,.2f}")
print(f"     Average PnL per Position: ${bank_camps['realized_pnl'].mean():,.2f}")
print(f"     Average Return per Position: {bank_camps['pnl_pct'].mean():+.2f}%")

print(f"\n2. THE 'NOISE-STOP HARVEST' TOLL ACROSS 5 SESSIONS:")
noise_stops = df_c[df_c["has_noise_stop"] & (df_c["realized_pnl"] < 0)]
print(f"   Positions killed by tight sub-1.8% stops: {len(noise_stops)} positions")
print(f"   Total Loss from noise stops: ${noise_stops['realized_pnl'].sum():,.2f}")
print(f"   Average Loss: ${noise_stops['realized_pnl'].mean():,.2f}")

print(f"\n3. PREMARKET ORPHANED POSITIONS:")
orphans = df_c[df_c["is_premarket_orphan"]]
print(f"   Orphaned Positions ({len(orphans)}): Total Loss: ${orphans['realized_pnl'].sum():,.2f}")

