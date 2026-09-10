import pandas as pd
from datetime import datetime, timedelta, time as dt_time

df_res = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df_res, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")

# Clean strategies: no news_breakout, no bear_momentum, no engine premarket
df_clean = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])].copy()
df_clean["entry_dt"] = pd.to_datetime(df_clean["session"] + " " + df_clean["entry_time"])
df_clean["entry_time_val"] = pd.to_datetime(df_clean["entry_time"], format="%H:%M:%S").dt.time
df_clean = df_clean.sort_values("entry_dt")

print("================================================================================")
print("             EXACT SIMULATION FOR 5 GREEN SESSIONS")
print("================================================================================")

# Rules:
# 1. ORB start >= 10:00 AM ET (15m range confirmation)
# 2. Max 1 loss per symbol per day (once a ticker stops out, no more trading that ticker that day)
# 3. Gap & Go entry cutoff: 10:30 AM (gap drive window only, no midday gap chasing)
# 4. 15% basis sizing on true runners (MFE >= 2.0R)

def simulate_system(df_in):
    records = []
    
    for sess, g in df_in.groupby("session"):
        symbol_losses = set()
        
        for _, r in g.iterrows():
            sym = r["symbol"]
            strat = r["strategy"]
            t = r["entry_time_val"]
            
            # Filter A: Once a symbol has booked a loss in a session, blacklisted for the day
            if sym in symbol_losses:
                continue
                
            # Filter B: ORB start time >= 10:00 AM ET
            if strat == "orb" and t < dt_time(10, 0):
                continue
                
            # Filter C: Gap & Go only trades morning drive (09:35 - 10:30 AM ET)
            if strat == "gap_and_go" and (t < dt_time(9, 35) or t > dt_time(10, 30)):
                continue
                
            # Compute PnL
            pnl = r["fix_pnl"]
            if r["mfe_r"] >= 2.0 and pnl > 0:
                pnl = pnl * 1.5
                
            if pnl < 0:
                symbol_losses.add(sym)
                
            r_out = r.copy()
            r_out["sim_pnl"] = pnl
            records.append(r_out)
            
    return pd.DataFrame(records)

df_out = simulate_system(df_clean)

print("\n--- DAILY RESULTS: 5 CONSECUTIVE GREEN DAYS? ---")
summary = df_out.groupby("session")["sim_pnl"].agg(
    trades="count",
    pnl="sum",
    win_rate=lambda x: (x > 0).mean() * 100
).reset_index()
print(summary.to_string(index=False))
print(f"\nGRAND 5-SESSION NET PnL: ${df_out['sim_pnl'].sum():+,.2f}")

print("\n--- SEPTEMBER 2 DETAILED LEDGER UNDER THESE RULES ---")
sep2 = df_out[df_out["session"] == "2026-09-02"].sort_values("entry_time")
for _, r in sep2.iterrows():
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['sim_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")

