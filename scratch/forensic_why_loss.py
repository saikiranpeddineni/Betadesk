import pandas as pd
import numpy as np

df = pd.read_csv("scratch/all_10_sessions_simulation.csv")
print(f"Total simulated trades: {len(df)}")

# 1. Performance by Strategy
strat_summary = df.groupby('strategy').agg(
    total_trades=('orig_pnl', 'count'),
    active_new=('fix_qty', lambda x: (x > 0).sum()),
    base_pnl=('orig_pnl', 'sum'),
    base_wins=('orig_pnl', lambda x: (x > 0).sum()),
    base_win_rate=('orig_pnl', lambda x: (x > 0).mean() * 100),
    new_pnl=('fix_pnl', 'sum'),
    new_wins=('fix_pnl', lambda x: (x > 0).sum()),
    new_win_rate=('fix_pnl', lambda x: (x > 0).sum() / max(1, (df.loc[x.index, 'fix_qty'] > 0).sum()) * 100),
    delta=('delta', 'sum')
).reset_index()

print("\n=== 1. PERFORMANCE BY STRATEGY (10 SESSIONS) ===")
print(strat_summary.to_string(index=False))

# 2. Performance by Ticker Price Category (< $10 penny/small cap vs $10-$50 mid cap vs > $50 large cap)
df['price_bucket'] = pd.cut(df['entry_px'], bins=[0, 10, 50, 10000], labels=['Micro (<$10)', 'Mid ($10-$50)', 'Large (>$50)'])
price_summary = df.groupby('price_bucket', observed=False).agg(
    trades=('orig_pnl', 'count'),
    base_pnl=('orig_pnl', 'sum'),
    base_win_rate=('orig_pnl', lambda x: (x > 0).mean() * 100),
    new_pnl=('fix_pnl', 'sum'),
    new_win_rate=('fix_pnl', lambda x: (x > 0).sum() / max(1, (df.loc[x.index, 'fix_qty'] > 0).sum()) * 100),
    delta=('delta', 'sum')
).reset_index()

print("\n=== 2. PERFORMANCE BY SHARE PRICE BUCKET ===")
print(price_summary.to_string(index=False))

# 3. Performance by Time of Day
df['entry_hour'] = pd.to_datetime(df['entry_time'], format='%H:%M:%S', errors='coerce').dt.hour
time_summary = df.groupby('entry_hour').agg(
    trades=('orig_pnl', 'count'),
    base_pnl=('orig_pnl', 'sum'),
    base_wr=('orig_pnl', lambda x: (x > 0).mean() * 100),
    new_pnl=('fix_pnl', 'sum'),
    new_wr=('fix_pnl', lambda x: (x > 0).sum() / max(1, (df.loc[x.index, 'fix_qty'] > 0).sum()) * 100),
    delta=('delta', 'sum')
).reset_index()

print("\n=== 3. PERFORMANCE BY ENTRY HOUR (ET) ===")
print(time_summary.to_string(index=False))

# 4. Performance by Side (Long vs Short)
side_summary = df.groupby('side').agg(
    trades=('orig_pnl', 'count'),
    base_pnl=('orig_pnl', 'sum'),
    base_wr=('orig_pnl', lambda x: (x > 0).mean() * 100),
    new_pnl=('fix_pnl', 'sum'),
    new_wr=('fix_pnl', lambda x: (x > 0).sum() / max(1, (df.loc[x.index, 'fix_qty'] > 0).sum()) * 100),
    delta=('delta', 'sum')
).reset_index()

print("\n=== 4. PERFORMANCE BY SIDE ===")
print(side_summary.to_string(index=False))

# 5. Win/Loss Payoff Metrics (Base vs New)
b_wins = df[df['orig_pnl'] > 0]['orig_pnl']
b_loss = df[df['orig_pnl'] < 0]['orig_pnl']
n_active = df[df['fix_qty'] > 0]
n_wins = n_active[n_active['fix_pnl'] > 0]['fix_pnl']
n_loss = n_active[n_active['fix_pnl'] < 0]['fix_pnl']

print("\n=== 5. PAYOFF & EXPECTANCY METRICS ===")
print(f"Base: Avg Win: ${b_wins.mean():.2f} | Avg Loss: ${b_loss.mean():.2f} | Win/Loss Ratio: {abs(b_wins.mean()/b_loss.mean()):.2f} | Win Rate: {len(b_wins)/len(df)*100:.1f}% | Expectancy: ${df['orig_pnl'].mean():.2f}/trade")
print(f"New:  Avg Win: ${n_wins.mean():.2f} | Avg Loss: ${n_loss.mean():.2f} | Win/Loss Ratio: {abs(n_wins.mean()/n_loss.mean()):.2f} | Win Rate: {len(n_wins)/len(n_active)*100:.1f}% | Expectancy: ${n_active['fix_pnl'].mean():.2f}/trade")
