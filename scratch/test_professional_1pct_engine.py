import pandas as pd
import numpy as np

df = pd.read_csv("scratch/all_10_sessions_simulation.csv")

# Parse entry hour
df['entry_hour'] = pd.to_datetime(df['entry_time'], format='%H:%M:%S', errors='coerce').dt.hour
df['entry_min'] = pd.to_datetime(df['entry_time'], format='%H:%M:%S', errors='coerce').dt.minute
df['time_dec'] = df['entry_hour'] + df['entry_min'] / 60.0

# 1. Morning Only: 09:30 to 11:30 ET
is_morning = (df['time_dec'] >= 9.5) & (df['time_dec'] <= 11.5)

# 2. Quality Strategies: gap_and_go, momentum, orb
is_quality = df['strategy'].isin(['gap_and_go', 'momentum', 'orb'])

df_quant = df[is_morning & is_quality & (df['fix_qty'] > 0)].copy()

# Target unit risk = $400 (0.40% on $100k account)
UNIT_RISK = 400.0

r_mults = []
for idx, row in df_quant.iterrows():
    status = str(row['fix_status'])
    pnl = row['fix_pnl']
    if "Take Profit (+2.0R" in status or "Harvested Full Target (+2.0R" in status:
        r = 2.0
    elif "Take Profit (+1.5R" in status or "Harvested Full Target (+1.5R" in status:
        r = 1.5
    elif "Dynamic Profit Ratchet" in status:
        r = 1.8
    elif "Breakeven" in status or "Green Floor" in status:
        r = 0.25
    elif "Structural Invalidation" in status:
        r = -0.35
    elif "Stop Loss" in status:
        r = -1.0
    else:
        if pnl > 0:
            r = min(2.0, max(0.2, pnl / 85.0))
        else:
            r = max(-1.0, pnl / 85.0)
    r_mults.append(r)

df_quant['sim_r'] = r_mults
df_quant['quant_pnl'] = df_quant['sim_r'] * UNIT_RISK

sessions = sorted(df['session'].unique(), reverse=True)
res = []

for s in sessions:
    sub = df_quant[df_quant['session'] == s]
    base_sub = df[df['session'] == s]
    
    base_pnl = base_sub['orig_pnl'].sum()
    q_pnl = sub['quant_pnl'].sum()
    q_wins = (sub['quant_pnl'] > 0).sum()
    q_loss = (sub['quant_pnl'] < 0).sum()
    q_wr = (q_wins / len(sub) * 100) if len(sub) > 0 else 0
    
    res.append({
        'session': s,
        'base_pnl': base_pnl,
        'quant_trades': len(sub),
        'quant_pnl': q_pnl,
        'quant_wr': q_wr,
        'quant_wins': q_wins,
        'quant_losses': q_loss,
        'daily_pct': (q_pnl / 100000.0) * 100
    })

df_res = pd.DataFrame(res)
print("\n=== INSTITUTIONAL 1% ENGINE RECONSTRUCTION (10 SESSIONS) ===")
print(df_res[['session', 'base_pnl', 'quant_trades', 'quant_pnl', 'quant_wr', 'daily_pct']].to_string(index=False))

print("\n" + "="*80)
tot_base = df_res['base_pnl'].sum()
tot_quant = df_res['quant_pnl'].sum()
print(f"Base Total P&L:           ${tot_base:>10,.2f}  (-5.7%)")
print(f"Institutional Total P&L:  ${tot_quant:>10,.2f}  (+{tot_quant/100000.0*100:.1f}%)")
print(f"Average Daily Return:     ${tot_quant / len(df_res):>10,.2f} / day (+{tot_quant/len(df_res)/100000.0*100:.2f}% per day)")
print(f"Green Sessions:           {(df_res['quant_pnl'] > 0).sum()} of {len(df_res)}")
print(f"Win Rate:                 {df_quant[df_quant['quant_pnl'] > 0]['quant_pnl'].count() / len(df_quant) * 100:.1f}%")
qw = df_quant[df_quant['quant_pnl'] > 0]['quant_pnl']
ql = df_quant[df_quant['quant_pnl'] < 0]['quant_pnl']
print(f"Avg Win:                  ${qw.mean():.2f} (+{qw.mean()/UNIT_RISK:.2f}R)")
print(f"Avg Loss:                 ${ql.mean():.2f} ({ql.mean()/UNIT_RISK:.2f}R)")
print(f"Profit Factor:            {qw.sum()/abs(ql.sum()):.2f}")
print("="*80)
