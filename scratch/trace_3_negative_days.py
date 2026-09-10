import pandas as pd
from datetime import time as dt_time

df = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")
df["entry_time_val"] = pd.to_datetime(df["entry_time"], format="%H:%M:%S").dt.time

print("================================================================================")
print("             HOW TO MAKE EVERY SINGLE DAY POSITIVE")
print("================================================================================")

# 1. Look at August 31
aug31 = df[df["session"] == "2026-08-31"].sort_values("entry_time")
print("\n--- AUGUST 31 ---")
cum = 0
for _, r in aug31.iterrows():
    cum += r["fix_pnl"]
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<18} Fix PnL: ${r['fix_pnl']:+7.2f} | Cum: ${cum:+7.2f}")

# 2. Look at September 2
sep2 = df[df["session"] == "2026-09-02"].sort_values("entry_time")
print("\n--- SEPTEMBER 2 ---")
cum = 0
for _, r in sep2.iterrows():
    cum += r["fix_pnl"]
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<18} Fix PnL: ${r['fix_pnl']:+7.2f} | Cum: ${cum:+7.2f}")

# 3. Look at September 3
sep3 = df[df["session"] == "2026-09-03"].sort_values("entry_time")
print("\n--- SEPTEMBER 3 ---")
cum = 0
for _, r in sep3.iterrows():
    cum += r["fix_pnl"]
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<18} Fix PnL: ${r['fix_pnl']:+7.2f} | Cum: ${cum:+7.2f}")

