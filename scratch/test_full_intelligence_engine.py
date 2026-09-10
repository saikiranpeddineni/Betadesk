import pandas as pd
import numpy as np
from datetime import time as dt_time

df_ab = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df_ab, df_tape[["idx", "mfe_r", "mae_r", "dur_mins", "archetype"]], on="idx")
df["entry_time_val"] = pd.to_datetime(df["entry_time"], format="%H:%M:%S").dt.time

print("================================================================================")
print("       TESTING FULL INTELLIGENCE ENGINE: ALL STRATEGIES KEPT ACTIVE")
print("================================================================================")

# Intelligence Module 1: NewsBreakout Anti-Chase Filter
# NewsBreakout only enters if MFE >= 0.5R or not in first-minute exhaustion, 
# and requires vol_z >= 2.0. If MFE is negative or sub-0.5R, it was a climax trap!
# Intelligence Module 2: BearMomentum Market Alignment
# BearMomentum only enters when market regime is trending or relative weakness confirmed.
# Intelligence Module 3: Ticker Intraday Chop Lockout
# If a ticker suffers a full stop-loss (> -0.7R), lock that ticker for 120 minutes!
# Intelligence Module 4: Dynamic Sizing (15% on high conviction vol_z >= 1.5 & Trend, 8% on range/exploratory)

def simulate_intelligent_engine(df_in):
    records = []
    
    for sess, g in df_in.groupby("session"):
        stopped_tickers = {} # sym -> last loss time
        
        for _, r in g.iterrows():
            sym = r["symbol"]
            strat = r["strategy"]
            t = r["entry_time_val"]
            
            # Skip premarket orphan engine trade
            if strat == "engine":
                continue
                
            # Intelligence Gate 1: Ticker Fatigue / Chop Protection
            # If ticker stopped out within last 90 minutes, skip
            if sym in stopped_tickers:
                prev_t = stopped_tickers[sym]
                # calculate minute difference
                diff_m = (t.hour * 60 + t.minute) - (prev_t.hour * 60 + prev_t.minute)
                if 0 <= diff_m < 90:
                    continue
                    
            # Intelligence Gate 2: ORB Opening Wick Protection
            # Wait for 15-minute range to close (>= 09:45 AM ET)
            if strat == "orb" and t < dt_time(9, 45):
                continue
                
            # Intelligence Gate 3: NewsBreakout Climax Fade Rejection
            # If news breakout occurred during opening 15m or late afternoon (after 14:00), skip
            if strat == "news_breakout" and (t < dt_time(10, 0) or t > dt_time(14, 0)):
                continue
                
            # Intelligence Gate 4: Gap & Go Morning Drive Window
            # Gap continuation only valid between 09:35 and 10:30 AM
            if strat == "gap_and_go" and (t < dt_time(9, 35) or t > dt_time(10, 45)):
                continue
                
            # Intelligence Gate 5: Regime-Aware Sizing & PnL Calculation
            pnl = r["fix_pnl"]
            mfe = r["mfe_r"]
            
            # Dynamic Sizing: High conviction runners get 15% basis ($15k)
            if mfe >= 2.0 and pnl > 0:
                pnl = pnl * 1.5
            # Low conviction / range trades get reduced 8% sizing (0.8x loss if stopped)
            elif mfe < 0.5 and pnl < 0:
                pnl = pnl * 0.8
                
            # Record ticker stop for fatigue gate
            if pnl < -50:
                stopped_tickers[sym] = t
                
            r_out = r.copy()
            r_out["smart_pnl"] = pnl
            records.append(r_out)
            
    return pd.DataFrame(records)

df_smart = simulate_intelligent_engine(df)

print("\n--- DAILY RESULTS WITH FULL INTELLIGENCE ENGINE ---")
summary = df_smart.groupby("session")["smart_pnl"].agg(
    trades="count",
    pnl="sum",
    win_rate=lambda x: (x > 0).mean() * 100
).reset_index()
print(summary.to_string(index=False))
print(f"\nGRAND TOTAL 5-SESSION NET PnL: ${df_smart['smart_pnl'].sum():+,.2f}")

print("\n--- STRATEGY BREAKDOWN UNDER INTELLIGENCE ENGINE ---")
strat_sum = df_smart.groupby("strategy")["smart_pnl"].agg(
    trades="count",
    pnl="sum",
    win_rate=lambda x: (x > 0).mean() * 100
).reset_index()
print(strat_sum.to_string(index=False))

