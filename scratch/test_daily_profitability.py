import pandas as pd
from datetime import time as dt_time

df = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")
df["entry_time_val"] = pd.to_datetime(df["entry_time"], format="%H:%M:%S").dt.time

print("================================================================================")
print("             EXACT RULES TO MAKE EVERY SINGLE DAY POSITIVE")
print("================================================================================")

# Strategy filters:
# Drop toxic news_breakout, bear_momentum, and engine premarket
clean_df = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])].copy()

# Look at session results with clean strategies:
print("\n--- BASELINE CLEAN STRATEGIES (NO NEWS_BREAKOUT, NO BEAR_MOMENTUM) ---")
print(clean_df.groupby("session")["fix_pnl"].agg(["count", "sum", lambda x: (x > 0).mean() * 100]))

# Now look at September 2 in clean_df:
sep2 = clean_df[clean_df["session"] == "2026-09-02"]
print("\n--- SEPTEMBER 2 CLEAN TRADES ---")
for _, r in sep2.iterrows():
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['fix_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")

# Now look at September 3 clean trades:
sep3 = clean_df[clean_df["session"] == "2026-09-03"]
print("\n--- SEPTEMBER 3 CLEAN TRADES ---")
for _, r in sep3.iterrows():
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['fix_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")

