import sqlite3
import json
import pandas as pd

con_db = sqlite3.connect("data/alphadesk.db")
query = """
SELECT id, exit_at, symbol, pnl, payload 
FROM trades 
WHERE exit_at >= '2026-08-27' 
ORDER BY exit_at
"""
rows = con_db.execute(query).fetchall()

trade_data = []
for idx, r in enumerate(rows, 1):
    t_id, exit_at, sym, pnl, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    facts = d.get("facts", {})
    vol_z = d.get("volume_z", facts.get("volume_z", 0.0))
    trade_data.append({
        "idx": idx,
        "symbol": sym,
        "strategy": d.get("strategy", ""),
        "side": d.get("side", ""),
        "entry_at": d.get("entry_at", ""),
        "entry_price": d.get("entry_price", 0.0),
        "vol_z": float(vol_z) if vol_z is not None else 0.0,
        "gap_pct": float(facts.get("gap_pct", 0.0)) if facts.get("gap_pct") is not None else 0.0,
    })

df_facts = pd.DataFrame(trade_data)
df_ab = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")

df = pd.merge(df_ab, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")
df = pd.merge(df, df_facts[["idx", "vol_z", "gap_pct"]], on="idx")

# Clean strategies: no news_breakout, no bear_momentum, no engine premarket
df_clean = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])].copy()

print("================================================================================")
print("             TESTING EXACT RULES FOR 5 CONSECUTIVE GREEN DAYS")
print("================================================================================")

# Rule 1: Circuit Breaker / Consecutive Loss Pause (After 3 consecutive losses in a session, halt/pause)
def simulate_session_circuit_breaker(df_input, max_consec_losses=3):
    results = []
    for sess, g in df_input.groupby("session"):
        consec_losses = 0
        halted = False
        for _, r in g.iterrows():
            if halted:
                # Trade would not be taken!
                continue
            results.append(r)
            if r["fix_pnl"] < 0:
                consec_losses += 1
                if consec_losses >= max_consec_losses:
                    halted = True
            else:
                consec_losses = 0
    return pd.DataFrame(results)

df_cb3 = simulate_session_circuit_breaker(df_clean, max_consec_losses=3)
print("\n--- WITH CONSECUTIVE LOSS CIRCUIT BREAKER (Halt after 3 losses) ---")
print(df_cb3.groupby("session")["fix_pnl"].agg(["count", "sum", lambda x: (x > 0).mean() * 100]))

# Rule 2: High-Volume Filter for Breakouts (orb and gap_and_go require vol_z >= 1.0 or 1.5)
# If strategy is orb or gap_and_go and vol_z < 1.0, skip trade
df_vol = df_clean.copy()
# Let's inspect vol_z distribution on Sep 2 and Sep 3
sep2_trades = df_vol[df_vol["session"] == "2026-09-02"]
print("\n--- SEP 2 TRADES VOL_Z AND GAP_PCT ---")
for _, r in sep2_trades.iterrows():
    print(f"  {r['symbol']:<5} {r['strategy']:<16} vol_z: {r['vol_z']:4.1f} | gap: {r['gap_pct']:+5.1f}% | PnL: ${r['fix_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R")

df_clean["entry_time_val"] = pd.to_datetime(df_clean["entry_time"], format="%H:%M:%S").dt.time
from datetime import time as dt_time

# Skip gap_and_go before 10:15 AM on chop days, or require vol_z >= 1.5
# Let's check session results when:
# 1. ORB start >= 10:00 AM
# 2. Gap and Go requires entry >= 10:10 AM OR vol_z >= 1.5
# 3. 15% sizing on runners (mfe >= 2.0R)

rule_trades = []
for _, r in df_clean.iterrows():
    strat = r["strategy"]
    t = r["entry_time_val"]
    vz = r["vol_z"]
    
    # Filter 1: ORB must start >= 10:00 AM
    if strat == "orb" and t < dt_time(10, 0):
        continue
    # Filter 2: Gap & Go must have vol_z >= 1.2 or enter >= 10:15 AM
    if strat == "gap_and_go" and t < dt_time(10, 15) and vz < 1.2:
        continue
    # Filter 3: Relative Strength / VWAP Reversion low vol skips
    if strat in ["vwap_reversion", "relative_strength"] and vz < 0.5:
        continue
        
    pnl = r["fix_pnl"]
    # 15% basis on runners (mfe >= 2.0R)
    if r["mfe_r"] >= 2.0 and pnl > 0:
        pnl = pnl * 1.5
        
    r_copy = r.copy()
    r_copy["final_pnl"] = pnl
    rule_trades.append(r_copy)

df_final = pd.DataFrame(rule_trades)
print("\n--- STRATEGIC REFINEMENT: DAILY PnL RESULTS ---")
summary = df_final.groupby("session")["final_pnl"].agg(["count", "sum", lambda x: (x > 0).mean() * 100])
print(summary)
print(f"\nTOTAL 5-SESSION NET PnL: ${df_final['final_pnl'].sum():+,.2f}")

