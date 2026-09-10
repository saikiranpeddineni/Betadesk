import pandas as pd
import numpy as np

df_ab = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")

# Merge the two on idx
df = pd.merge(df_ab, df_tape[["idx", "mfe_r", "mae_r", "dur_mins", "archetype", "giveback_r", "post_exit_peak_r"]], on="idx")

print("================================================================================")
print("             DEEP QUANT FORENSIC AUDIT: WHY IS THE BOT STILL NEGATIVE?")
print("================================================================================")

# 1. Strategy Breakdown in Fixed Code
strat_summary = df.groupby("strategy").agg(
    trades=("idx", "count"),
    orig_pnl=("orig_pnl", "sum"),
    fix_pnl=("fix_pnl", "sum"),
    delta=("delta", "sum"),
    avg_fix_pnl=("fix_pnl", "mean"),
    fix_wins=("fix_pnl", lambda x: (x > 0).sum()),
    avg_mfe_r=("mfe_r", "mean"),
    avg_mae_r=("mae_r", "mean")
).reset_index()
strat_summary["fix_win_rate"] = strat_summary["fix_wins"] / strat_summary["trades"] * 100
print("\n--- 1. FIXED PnL BY STRATEGY ---")
print(strat_summary.to_string(index=False))

# 2. MFE Breakdown: How many trades actually had profit potential?
mfe_bins = [-10, 0.0, 0.5, 1.0, 1.5, 2.0, 5.0, 100.0]
mfe_labels = ["Negative (<0R)", "Sub-0.5R (0 to 0.5R)", "0.5R to 1.0R", "1.0R to 1.5R", "1.5R to 2.0R", "2.0R to 5.0R", "Super Runners (>=5.0R)"]
df["mfe_bracket"] = pd.cut(df["mfe_r"], bins=mfe_bins, labels=mfe_labels)

mfe_summary = df.groupby("mfe_bracket", observed=False).agg(
    count=("idx", "count"),
    orig_pnl=("orig_pnl", "sum"),
    fix_pnl=("fix_pnl", "sum"),
    avg_fix_pnl=("fix_pnl", "mean")
).reset_index()
print("\n--- 2. PERFORMANCE BY MAXIMUM FAVORABLE EXCURSION (MFE) ---")
print(mfe_summary.to_string(index=False))

# 3. Why did the Sub-1.0R trades bleed?
sub_1r = df[df["mfe_r"] < 1.0]
print(f"\n--- 3. THE SUB-1.0R BLEED (TRADES THAT NEVER REACHED 1.0R) ---")
print(f"Count: {len(sub_1r)} / {len(df)} ({len(sub_1r)/len(df)*100:.1f}% of all trades)")
print(f"Total Loss in Fixed Code: ${sub_1r['fix_pnl'].sum():,.2f}")
print(f"Average Loss: ${sub_1r['fix_pnl'].mean():,.2f}")
print(f"Strategies of Sub-1.0R trades:")
print(sub_1r["strategy"].value_counts())

# 4. Sizing Cap Penalty on True Runners (MFE >= 2.0R)
runners = df[df["mfe_r"] >= 2.0]
print(f"\n--- 4. THE SIZING CAP IMPACT ON TRUE RUNNERS (MFE >= 2.0R) ---")
print(f"Count: {len(runners)} trades")
print(f"Original PnL (with $20k+ basis): ${runners['orig_pnl'].sum():,.2f}")
print(f"Fixed PnL (with $10k basis):     ${runners['fix_pnl'].sum():,.2f}")
print(f"Profit Lost due to Sizing Cap:   ${runners['fix_pnl'].sum() - runners['orig_pnl'].sum():,.2f}")
print("Runners details:")
for _, r in runners.iterrows():
    print(f"  {r['session']} {r['symbol']:<5} {r['strategy']:<15} MFE: {r['mfe_r']:.1f}R | Orig: ${r['orig_pnl']:+8.2f} (qty {int(r['orig_qty'])}) -> Fixed: ${r['fix_pnl']:+8.2f} (qty {int(r['fix_qty'])})")

# 5. Exit Reasons in Fixed Code: Where did the losses come from?
print("\n--- 5. FIXED PnL BY FIX STATUS / REASON ---")
status_summary = df.groupby("fix_status").agg(
    count=("idx", "count"),
    fix_pnl=("fix_pnl", "sum"),
    orig_pnl=("orig_pnl", "sum"),
    delta=("delta", "sum")
).reset_index()
print(status_summary.to_string(index=False))

# 6. Time of Day Analysis
df["entry_hour"] = df["entry_time"].str[:2].astype(int)
time_summary = df.groupby("entry_hour").agg(
    count=("idx", "count"),
    orig_pnl=("orig_pnl", "sum"),
    fix_pnl=("fix_pnl", "sum"),
    win_rate=("fix_pnl", lambda x: (x > 0).mean() * 100)
).reset_index()
print("\n--- 6. PERFORMANCE BY ENTRY HOUR ---")
print(time_summary.to_string(index=False))

# 7. Day-by-Day Win/Loss and Expectancy
print("\n--- 7. SESSION EXPECTANCY IN FIXED CODE ---")
for sess, g in df.groupby("session"):
    wins = g[g["fix_pnl"] > 0]
    losses = g[g["fix_pnl"] < 0]
    wr = len(wins) / len(g) * 100 if len(g) > 0 else 0
    avg_w = wins["fix_pnl"].mean() if len(wins) > 0 else 0
    avg_l = abs(losses["fix_pnl"].mean()) if len(losses) > 0 else 0
    rr_ratio = avg_w / avg_l if avg_l > 0 else 0
    print(f"  {sess}: {len(g):2d} trades | PnL: ${g['fix_pnl'].sum():+8.2f} | WR: {wr:4.1f}% | Avg Win: ${avg_w:6.2f} | Avg Loss: ${avg_l:6.2f} | Payoff: {rr_ratio:.2f}")

