import pandas as pd
from datetime import time as dt_time

df_res = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df_res, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")
df_clean = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])].copy()
df_clean["entry_time_val"] = pd.to_datetime(df_clean["entry_time"], format="%H:%M:%S").dt.time

sep2 = df_clean[df_clean["session"] == "2026-09-02"]

print("================================================================================")
print("             SEPTEMBER 2: ALL REMAINING TRADES")
print("================================================================================")
cum = 0
for _, r in sep2.iterrows():
    if r["strategy"] == "orb" and r["entry_time_val"] < dt_time(10, 0):
        continue
    cum += r["fix_pnl"]
    print(f"  #{r['idx']:2d} {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['fix_pnl']:+7.2f} | Cum: ${cum:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")
