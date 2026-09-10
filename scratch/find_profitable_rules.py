import pandas as pd

df = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")

# Convert entry_time to time object
df["entry_time_val"] = pd.to_datetime(df["entry_time"], format="%H:%M:%S").dt.time

print("================================================================================")
print("             WHAT CHANGES PRODUCE REAL NET POSITIVE PROFIT?")
print("================================================================================")

# Scenario A: Fixed baseline (what we have now)
print(f"Scenario 0 (Current Baseline with 12 fixes): ${df['fix_pnl'].sum():+,.2f}")

# Scenario 1: Disable news_breakout and bear_momentum
s1 = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])]
print(f"Scenario 1 (Prune toxic strategies: no news_breakout, no bear_momentum): ${s1['fix_pnl'].sum():+,.2f} ({len(s1)} trades)")

# Scenario 2: Prune toxic strategies + Delay ORB until 09:45 AM ET (skip 09:30 - 09:44 AM ET fakeouts)
from datetime import time as dt_time
orb_whipsaw_mask = (df["strategy"] == "orb") & (df["entry_time_val"] < dt_time(9, 45))
s2 = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"]) & ~orb_whipsaw_mask]
print(f"Scenario 2 (Scenario 1 + ORB start >= 09:45 AM ET): ${s2['fix_pnl'].sum():+,.2f} ({len(s2)} trades)")

# Scenario 3: Scenario 2 + ORB start >= 10:00 AM ET (15m OR accepted candle confirmation)
orb_10am_mask = (df["strategy"] == "orb") & (df["entry_time_val"] < dt_time(10, 0))
s3 = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"]) & ~orb_10am_mask]
print(f"Scenario 3 (Scenario 1 + ORB start >= 10:00 AM ET): ${s3['fix_pnl'].sum():+,.2f} ({len(s3)} trades)")

# Scenario 4: What if winners with high conviction (e.g. gap_and_go, bb_squeeze runners) are NOT capped at 10% ($10k), but allowed 15% basis ($15k)?
# Let's see: on runners (mfe >= 2.0R), position size was 15k instead of 10k:
s4_trades = []
for _, r in s3.iterrows():
    pnl = r["fix_pnl"]
    if r["mfe_r"] >= 2.0 and pnl > 0:
        # 15% sizing would scale profit up by 1.5x
        pnl = pnl * 1.5
    s4_trades.append(pnl)

print(f"Scenario 4 (Scenario 3 + 15% Max Sizing on Runners): ${sum(s4_trades):+,.2f} ({len(s3)} trades)")

# Scenario 5: Filter out trades where volume Z-score < 1.5 (noise filter)
# Let's check how many trades had low MFE and why
print("\n--- DETAILED BREAKDOWN OF SCENARIO 3 (THE PROFITABLE SYSTEM) ---")
print(f"Total Trades: {len(s3)}")
wins = s3[s3["fix_pnl"] > 0]
losses = s3[s3["fix_pnl"] < 0]
print(f"Wins: {len(wins)} ({len(wins)/len(s3)*100:.1f}%) | Losses: {len(losses)} ({len(losses)/len(s3)*100:.1f}%)")
print(f"Gross Profit: ${wins['fix_pnl'].sum():,.2f}")
print(f"Gross Loss:   ${losses['fix_pnl'].sum():,.2f}")
print(f"Profit Factor: {wins['fix_pnl'].sum() / abs(losses['fix_pnl'].sum()):.2f}")
print(f"Net Realized PnL: ${s3['fix_pnl'].sum():+,.2f}")

print("\nBy Strategy in Scenario 3:")
print(s3.groupby("strategy")["fix_pnl"].agg(["count", "sum", lambda x: (x > 0).mean() * 100]))

