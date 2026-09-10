import pandas as pd
import numpy as np

df = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")

# Sort by entry_time within each session
df = df.sort_values(by=["session", "entry_time"])

print("================================================================================")
print("             INTRADAY CUMULATIVE PnL TRAJECTORIES (ALL 5 SESSIONS)")
print("================================================================================")

for sess, g in df.groupby("session"):
    print(f"\n==================== SESSION: {sess} ====================")
    cum_orig = 0.0
    cum_fix = 0.0
    peak_fix = 0.0
    trough_fix = 0.0
    
    records = []
    for _, r in g.iterrows():
        cum_orig += r["orig_pnl"]
        cum_fix += r["fix_pnl"]
        peak_fix = max(peak_fix, cum_fix)
        trough_fix = min(trough_fix, cum_fix)
        records.append({
            "idx": r["idx"],
            "time": r["entry_time"],
            "sym": r["symbol"],
            "strat": r["strategy"],
            "side": r["side"],
            "fix_pnl": r["fix_pnl"],
            "cum_fix": cum_fix,
            "mfe_r": r["mfe_r"],
            "status": r["fix_status"]
        })
    df_sess = pd.DataFrame(records)
    print(f"Session Peak Intraday PnL:   ${peak_fix:+,.2f}")
    print(f"Session Trough Intraday PnL: ${trough_fix:+,.2f}")
    print(f"Session Final PnL:           ${cum_fix:+,.2f}")
    print("\nTrades sequence:")
    for _, row in df_sess.iterrows():
        print(f"  #{row['idx']:2d} {row['time']} {row['sym']:<5} {row['strat']:<16} {row['side']:<5} | PnL: ${row['fix_pnl']:+8.2f} | Cum: ${row['cum_fix']:+8.2f} | MFE: {row['mfe_r']:+4.1f}R | {row['status']}")

