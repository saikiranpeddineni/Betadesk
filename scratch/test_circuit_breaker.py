import pandas as pd
from datetime import datetime, timedelta

df_res = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
df = pd.merge(df_res, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")

# Clean strategies: no news_breakout, no bear_momentum, no engine premarket
df_clean = df[~df["strategy"].isin(["news_breakout", "bear_momentum", "engine"])].copy()

# Sort by session and entry_time
df_clean["entry_dt"] = pd.to_datetime(df_clean["session"] + " " + df_clean["entry_time"])
df_clean = df_clean.sort_values("entry_dt")

print("================================================================================")
print("     TESTING 60-MINUTE CIRCUIT BREAKER (3 CONSECUTIVE LOSSES -> 60m COOLDOWN)")
print("================================================================================")

def simulate_circuit_breaker(df_in, max_consec=3, cooldown_mins=60):
    records = []
    
    for sess, g in df_in.groupby("session"):
        consec_losses = 0
        cooldown_until = None
        
        for _, r in g.iterrows():
            entry_t = r["entry_dt"]
            
            # Check if we are currently in session circuit breaker cooldown
            if cooldown_until is not None and entry_t < cooldown_until:
                # Trade skipped by circuit breaker
                continue
                
            # Take the trade
            pnl = r["fix_pnl"]
            
            # 15% sizing on true runners (MFE >= 2.0R)
            if r["mfe_r"] >= 2.0 and pnl > 0:
                pnl = pnl * 1.5
                
            r_out = r.copy()
            r_out["sim_pnl"] = pnl
            records.append(r_out)
            
            # Update consecutive loss count
            if pnl < 0:
                consec_losses += 1
                if consec_losses >= max_consec:
                    cooldown_until = entry_t + timedelta(minutes=cooldown_mins)
                    consec_losses = 0 # reset after tripping circuit breaker
            else:
                consec_losses = 0
                
    return pd.DataFrame(records)

df_cb = simulate_circuit_breaker(df_clean, max_consec=3, cooldown_mins=60)

print("\n--- DAILY PnL RESULTS WITH 60-MIN CIRCUIT BREAKER & CLEAN STRATEGIES ---")
sess_summary = df_cb.groupby("session")["sim_pnl"].agg(
    trades="count",
    pnl="sum",
    win_rate=lambda x: (x > 0).mean() * 100
).reset_index()
print(sess_summary.to_string(index=False))
print(f"\nTOTAL 5-SESSION NET PnL: ${df_cb['sim_pnl'].sum():+,.2f}")

