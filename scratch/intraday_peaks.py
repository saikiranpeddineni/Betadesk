import pandas as pd

df = pd.read_csv("scratch/latest_code_vs_legacy_138_trades.csv")

for sess, g in df.groupby("session"):
    g_sorted = g.sort_values("entry_time")
    cum_orig = 0.0
    peak_orig = -999999.0
    peak_orig_time = ""
    
    cum_fix = 0.0
    peak_fix = -999999.0
    peak_fix_time = ""
    
    trajectory = []
    for _, r in g_sorted.iterrows():
        cum_orig += r["orig_pnl"]
        if cum_orig > peak_orig:
            peak_orig = cum_orig
            peak_orig_time = r["entry_time"]
            
        cum_fix += r["fix_pnl"]
        if cum_fix > peak_fix:
            peak_fix = cum_fix
            peak_fix_time = r["entry_time"]
            
        trajectory.append((r["entry_time"], r["symbol"], r["strategy"], r["fix_pnl"], cum_fix, r["fix_status"]))
        
    eod_orig = cum_orig
    eod_fix = cum_fix
    print(f"================================================================")
    print(f"SESSION: {sess}")
    print(f"================================================================")
    print(f"LEGACY:      Peak P&L: ${peak_orig:>9.2f} at {peak_orig_time} -> Final EOD: ${eod_orig:>9.2f} (Giveback: ${eod_orig - peak_orig:>9.2f})")
    print(f"LATEST CODE: Peak P&L: ${peak_fix:>9.2f} at {peak_fix_time} -> Final EOD: ${eod_fix:>9.2f} (Giveback: ${eod_fix - peak_fix:>9.2f})")
    print("\n--- Intraday Decay after Peak ---")
    post_peak_decay = 0.0
    post_peak_trades = 0
    for t_time, sym, strat, pnl, c_fix, status in trajectory:
        if t_time > peak_fix_time:
            post_peak_trades += 1
            post_peak_decay += pnl
            print(f"   {t_time} | {sym:<5} | {strat:<18} | PnL: ${pnl:>8.2f} | Running: ${c_fix:>8.2f} | {status[:35]}")
    print(f"Total Post-Peak Churn: {post_peak_trades} trades, Net Decay: ${post_peak_decay:>8.2f}\n")
