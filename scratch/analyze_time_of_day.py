import pandas as pd

df = pd.read_csv("scratch/latest_code_vs_legacy_138_trades.csv")
df["hour"] = pd.to_datetime(df["entry_time"], format="%H:%M:%S").dt.hour

def get_time_bucket(t_str):
    h, m, _ = map(int, t_str.split(":"))
    tot_m = h * 60 + m
    if tot_m < 9 * 60 + 45:
        return "1. Pre-09:45 Open Noise"
    elif tot_m <= 10 * 60 + 30:
        return "2. 09:45-10:30 Prime Drive"
    elif tot_m <= 11 * 60 + 30:
        return "3. 10:30-11:30 Mid-Morning"
    elif tot_m <= 14 * 60:
        return "4. 11:30-14:00 Lunchtime Chop"
    else:
        return "5. 14:00-16:00 Afternoon / MOC"

df["time_bucket"] = df["entry_time"].apply(get_time_bucket)

print("================================================================================")
print("             PERFORMANCE BY TIME OF DAY (ALL 5 SESSIONS)")
print("================================================================================")

for bucket, g in sorted(df.groupby("time_bucket")):
    orig_sum = g["orig_pnl"].sum()
    fix_sum = g["fix_pnl"].sum()
    orig_wins = (g["orig_pnl"] > 0).sum()
    fix_wins = (g["fix_pnl"] > 0).sum()
    active_fix = g[g["fix_qty"] > 0]
    active_cnt = len(active_fix)
    
    print(f"\nTime Window: {bucket}")
    print(f"Total Trades: {len(g)} recorded | {active_cnt} active executed in latest code")
    print(f"Legacy P&L:      ${orig_sum:>9.2f} (WR: {orig_wins}/{len(g)} = {orig_wins/len(g)*100:.1f}%)")
    print(f"Latest Code P&L: ${fix_sum:>9.2f} (WR: {fix_wins}/{active_cnt} = {fix_wins/max(1, active_cnt)*100:.1f}%)")
    print(f"Alpha Generated: ${fix_sum - orig_sum:>9.2f}")
