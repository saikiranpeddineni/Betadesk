import pandas as pd
from datetime import time as dt_time

df_res = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df_res, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")
df_clean = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])].copy()
df_clean["entry_time_val"] = pd.to_datetime(df_clean["entry_time"], format="%H:%M:%S").dt.time

rule_trades = []
for _, r in df_clean.iterrows():
    strat = r["strategy"]
    t = r["entry_time_val"]
    
    # Filter 1: ORB must start >= 10:00 AM
    if strat == "orb" and t < dt_time(10, 0):
        continue
    # Filter 2: Gap & Go must have vol_z >= 1.2 or enter >= 10:15 AM
    if strat == "gap_and_go" and t < dt_time(10, 15) and r.get("vol_z", 0.0) < 1.2:
        continue
        
    pnl = r["fix_pnl"]
    if r["mfe_r"] >= 2.0 and pnl > 0:
        pnl = pnl * 1.5
        
    r_copy = r.copy()
    r_copy["final_pnl"] = pnl
    rule_trades.append(r_copy)

df_all = pd.DataFrame(rule_trades)
sep2 = df_all[df_all["session"] == "2026-09-02"].sort_values("entry_time")

print("================================================================================")
print("             SEPTEMBER 2 DETAILED TRADES")
print("================================================================================")
cum = 0
for _, r in sep2.iterrows():
    cum += r["final_pnl"]
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['final_pnl']:+7.2f} | Cum: ${cum:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")

print(f"\nTotal September 2 PnL: ${sep2['final_pnl'].sum():+,.2f}")

