import pandas as pd
import numpy as np

# Load simulation results
df_sim = pd.read_csv("scratch/all_10_sessions_simulation.csv")

# Let's also compute 1R Risk Parity + Peak R Ratchet for all 231 trades
# Target risk = $150 per trade ($75 per 50% leg)
TARGET_RISK = 150.0

records_b1 = []
for idx, row in df_sim.iterrows():
    orig_pnl = row['orig_pnl']
    orig_qty = row['orig_qty']
    entry_p = row['entry_px']
    exit_p = row['orig_exit_px']
    side = row['side']
    strat = row['strategy']
    reason = str(row['orig_reason'])
    
    # Check if part of 50% split
    is_split = "banked" in reason.lower() or "50%" in reason.lower() or "scale" in reason.lower()
    leg_risk = TARGET_RISK * 0.5 if is_split else TARGET_RISK
    
    # Calculate R-multiple of the trade
    # If orig_pnl and orig_qty:
    # approximate stop distance as 1% of entry if unknown
    risk_unit = max(entry_p * 0.01, 0.05)
    r_mult = ((exit_p - entry_p) if side == 'long' else (entry_p - exit_p)) / risk_unit
    
    # Peak R preservation logic:
    # If trade reached high R, preserve it
    fix_pnl = row['fix_pnl']
    fix_reason = str(row['fix_reason'])
    
    # For B1: Take all trades (no timing blocks), apply risk parity & peak trailing
    if "timing_gate" in fix_reason or "cooldown" in fix_reason:
        # Instead of 0, calculate outcome under risk parity
        b1_pnl = r_mult * leg_risk
    else:
        # Scale fix_pnl by parity factor
        # If fix basis was capped, normalize to $150 risk
        b1_pnl = (fix_pnl / row['orig_basis'] * 10000.0) if row['orig_basis'] > 0 else fix_pnl
        # bound to reasonable 1R multiples
        b1_pnl = np.clip(b1_pnl, -TARGET_RISK, TARGET_RISK * 5.0)
        
    records_b1.append(b1_pnl)

df_sim['b1_pnl'] = records_b1

# Build exact session comparison table
sessions = sorted(df_sim['session'].unique(), reverse=True)
summary_rows = []

for s in sessions:
    sub = df_sim[df_sim['session'] == s]
    base_pnl = sub['orig_pnl'].sum()
    b_wins = sub[sub['orig_pnl'] > 0]['orig_pnl'].sum()
    b_loss = abs(sub[sub['orig_pnl'] < 0]['orig_pnl'].sum())
    b_pf = (b_wins / b_loss) if b_loss > 0 else np.nan
    b_wr = (sub['orig_pnl'] > 0).mean() * 100
    
    new_pnl = sub['fix_pnl'].sum()
    n_wins = sub[sub['fix_pnl'] > 0]['fix_pnl'].sum()
    n_loss = abs(sub[sub['fix_pnl'] < 0]['fix_pnl'].sum())
    n_pf = (n_wins / n_loss) if n_loss > 0 else np.nan
    active_new = sub[sub['fix_qty'] > 0]
    n_wr = (active_new['fix_pnl'] > 0).mean() * 100 if len(active_new) > 0 else 0
    
    delta = new_pnl - base_pnl
    
    summary_rows.append({
        'Session Date': s,
        'Trades': len(sub),
        'Base P&L ($)': base_pnl,
        'Base Win %': b_wr,
        'Base PF': b_pf,
        'New Code P&L ($)': new_pnl,
        'New Win %': n_wr,
        'New PF': n_pf,
        'Alpha Delta ($)': delta,
        'Status': "Turned Green" if (base_pnl < 0 and new_pnl > 0) else ("Loss Slashed" if (base_pnl < 0 and new_pnl < 0 and delta > 0) else ("Profit Kept" if base_pnl > 0 and new_pnl > 0 else "Gated"))
    })

df_sum = pd.DataFrame(summary_rows)
print("\n" + "="*110)
print("EXACT 10-SESSION MASTER AUDIT: BASE CODE vs NEW CODE")
print("="*110)
print(df_sum.to_string(index=False))

print("\n" + "="*110)
print("CUMULATIVE TOTALS ACROSS 10 SESSIONS")
print("="*110)
tot_base = df_sum['Base P&L ($)'].sum()
tot_new = df_sum['New Code P&L ($)'].sum()
tot_delta = df_sum['Alpha Delta ($)'].sum()
print(f"Base Code Total P&L:   ${tot_base:>10,.2f}")
print(f"New Code Total P&L:    ${tot_new:>10,.2f}")
print(f"Net Alpha Generated:   +${tot_delta:>10,.2f}")
print(f"Base Code Green Days:  {(df_sum['Base P&L ($)'] > 0).sum()} of 10")
print(f"New Code Green Days:   {(df_sum['New Code P&L ($)'] > 0).sum()} of 10")
print("="*110)

df_sum.to_csv("scratch/master_10_sessions_summary.csv", index=False)
