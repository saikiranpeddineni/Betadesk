import pandas as pd

df = pd.read_csv("scratch/latest_code_vs_legacy_138_trades.csv")

# Solution A: Fleet-wide Entry Cutoff at 11:30 AM ET
# Solution B: Daily Profit Lock (Arms at +$250, locks 70% of peak profit)
# Solution C: Both Combined (Morning Drive Only + Daily Profit Lock)

print("================================================================================")
print("       COMPARATIVE ARCHITECTURAL AUDIT: SOLVING EOD PROFIT DECAY")
print("================================================================================")

for label, cutoff_hour, arm_thresh, lock_pct in [
    ("Current Latest Code (No Afternoon Restriction, No Low Profit Lock)", None, 2000.0, 0.75),
    ("Approach 1: Fleet Entry Cutoff at 11:30 AM ET (Morning Drive Only)", "11:30:00", 2000.0, 0.75),
    ("Approach 2: Daily Profit Lock (Arms at +$250, Locks 70% of Peak)", None, 250.0, 0.70),
    ("Approach 3: Complete Professional Edge (11:30 AM Cutoff + +$250 Profit Lock)", "11:30:00", 250.0, 0.70),
]:
    sess_results = []
    
    for sess, g in df.groupby("session"):
        g_sorted = g.sort_values("entry_time")
        daily_cum = 0.0
        peak_cum = 0.0
        halted = False
        
        for _, r in g_sorted.iterrows():
            if r["fix_qty"] == 0:
                continue
                
            t_str = r["entry_time"]
            
            # Check Halt
            if halted:
                continue
                
            # Check Cutoff
            if cutoff_hour and t_str > cutoff_hour:
                continue
                
            pnl = r["fix_pnl"]
            daily_cum += pnl
            
            if daily_cum > peak_cum:
                peak_cum = daily_cum
                
            # Check Profit Lock Trip
            if peak_cum >= arm_thresh:
                floor = peak_cum * lock_pct
                if daily_cum <= floor:
                    halted = True
                    
        sess_results.append((sess, daily_cum))
        
    df_sess = pd.DataFrame(sess_results, columns=["session", "pnl"])
    tot = df_sess["pnl"].sum()
    green_days = (df_sess["pnl"] > 0).sum()
    print(f"\n--- {label} ---")
    for _, row in df_sess.iterrows():
        print(f"   {row['session']}: ${row['pnl']:>8.2f}")
    print(f"   TOTAL 5-SESSION P&L: ${tot:>8.2f} | Green Days: {green_days}/5")
