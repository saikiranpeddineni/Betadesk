import sqlite3
import json
import pandas as pd
import numpy as np

conn = sqlite3.connect('data/alphadesk.db')
trades_df = pd.read_sql_query("SELECT * FROM trades WHERE exit_at LIKE '2026-09-08%' ORDER BY exit_at ASC", conn)

records = []
for idx, r in trades_df.iterrows():
    p = json.loads(r['payload']) if r['payload'] else {}
    records.append({**r.to_dict(), **p})

df = pd.DataFrame(records)
for col in ['pnl', 'pnl_pct', 'r_multiple', 'qty', 'entry_price', 'exit_price']:
    df[col] = pd.to_numeric(df[col], errors='coerce')

df['entry_at'] = pd.to_datetime(df['entry_at'])
df['exit_at'] = pd.to_datetime(df['exit_at'])
df['cum_pnl'] = df['pnl'].cumsum()

# Starting equity from log: $91,957.42
start_equity = 91957.42
df['equity'] = start_equity + df['cum_pnl']
df['peak_equity'] = df['equity'].cummax()
df['drawdown'] = df['equity'] - df['peak_equity']
df['drawdown_pct'] = (df['drawdown'] / df['peak_equity']) * 100.0

print("=== INTRADAY PNL CURVE & DRAWDOWN ===")
print(f"Start Equity: ${start_equity:,.2f}")
print(f"Peak Equity: ${df['equity'].max():,.2f} (Peak PnL: +${df['cum_pnl'].max():,.2f})")
print(f"Min Equity: ${df['equity'].min():,.2f} (Trough PnL: ${df['cum_pnl'].min():,.2f})")
print(f"Final Equity: ${df['equity'].iloc[-1]:,.2f} (Final PnL: +${df['cum_pnl'].iloc[-1]:,.2f})")
print(f"Max Intraday Drawdown: ${df['drawdown'].min():,.2f} ({df['drawdown_pct'].min():.2f}%)")

# Hourly PnL
df['exit_hour_utc'] = df['exit_at'].dt.hour
df['exit_hour_et'] = df['exit_hour_utc'] - 4 # EDT is UTC-4
hourly = df.groupby('exit_hour_et').agg(
    trades=('pnl', 'count'),
    net_pnl=('pnl', 'sum'),
    wins=('pnl', lambda x: (x > 0).sum()),
    losses=('pnl', lambda x: (x < 0).sum())
).reset_index()
print("\n=== HOURLY PNL BREAKDOWN (ET) ===")
print(hourly.to_string(index=False))

# Sizing disparity analysis
print("\n=== SIZING DISPARITY ANALYSIS ===")
# Planned risk per trade = qty * |entry_price - stop_loss|
orders_df = pd.read_sql_query("SELECT payload FROM orders WHERE ts LIKE '2026-09-08%'", conn)
entry_orders = []
for idx, r in orders_df.iterrows():
    p = json.loads(r['payload']) if r['payload'] else {}
    if p.get('leg') == 'entry' and p.get('stop_loss') is not None:
        risk = abs(p['filled_avg_price'] - p['stop_loss']) * p['qty']
        entry_orders.append({
            'symbol': p['symbol'],
            'strategy': p['strategy'],
            'price': p['filled_avg_price'],
            'stop_dist': abs(p['filled_avg_price'] - p['stop_loss']),
            'stop_pct': abs(p['filled_avg_price'] - p['stop_loss']) / p['filled_avg_price'] * 100,
            'qty': p['qty'],
            'notional': p['filled_avg_price'] * p['qty'],
            'planned_dollar_risk': risk,
            'risk_pct_equity': (risk / start_equity) * 100
        })

eodf = pd.DataFrame(entry_orders)
print(f"Planned Dollar Risk per Entry: Min=${eodf['planned_dollar_risk'].min():.2f}, Max=${eodf['planned_dollar_risk'].max():.2f}, Mean=${eodf['planned_dollar_risk'].mean():.2f}, Median=${eodf['planned_dollar_risk'].median():.2f}")
print("Top 5 Highest Planned Risk Entries:")
print(eodf.sort_values('planned_dollar_risk', ascending=False)[['symbol', 'strategy', 'price', 'stop_pct', 'qty', 'notional', 'planned_dollar_risk', 'risk_pct_equity']].head(5).to_string(index=False))
print("\nTop 5 Lowest Planned Risk Entries:")
print(eodf.sort_values('planned_dollar_risk', ascending=True)[['symbol', 'strategy', 'price', 'stop_pct', 'qty', 'notional', 'planned_dollar_risk', 'risk_pct_equity']].head(5).to_string(index=False))

# COUNTERFACTUAL SIMULATION 1: What if BB Squeeze and News Breakout were gated off?
df_filtered = df[~df['strategy'].isin(['bb_squeeze', 'news_breakout'])]
pnl_filtered = df_filtered['pnl'].sum()
wins_filtered = df_filtered[df_filtered['pnl'] > 0]
losses_filtered = df_filtered[df_filtered['pnl'] < 0]
gw_f = wins_filtered['pnl'].sum()
gl_f = abs(losses_filtered['pnl'].sum())
pf_f = gw_f / gl_f if gl_f > 0 else np.nan

print("\n=== COUNTERFACTUAL 1: Exclude BB Squeeze & News Breakout ===")
print(f"Filtered Trades: {len(df_filtered)} (vs {len(df)} actual)")
print(f"Filtered Net PnL: +${pnl_filtered:,.2f} (vs +${df['pnl'].sum():,.2f} actual, +${pnl_filtered - df['pnl'].sum():,.2f} improvement!)")
print(f"Filtered Win Rate: {len(wins_filtered)/len(df_filtered)*100:.2f}% (vs {len(df[df['pnl']>0])/len(df)*100:.2f}%)")
print(f"Filtered Profit Factor: {pf_f:.2f} (vs {df[df['pnl']>0]['pnl'].sum()/abs(df[df['pnl']<0]['pnl'].sum()):.2f})")

# COUNTERFACTUAL SIMULATION 2: True Fixed Risk Sizing ($100 per 1R trade)
# PnL = r_multiple * $100
df_risk_norm = df.copy()
df_risk_norm['norm_pnl'] = df_risk_norm['r_multiple'] * 100.0 # $100 per R
norm_pnl_all = df_risk_norm['norm_pnl'].sum()
norm_pnl_filtered = df_risk_norm[~df_risk_norm['strategy'].isin(['bb_squeeze', 'news_breakout'])]['norm_pnl'].sum()

print("\n=== COUNTERFACTUAL 2: Normalized True Risk Sizing ($100 per 1R) ===")
print(f"Actual PnL with Inverted Capital Sizing: +${df['pnl'].sum():,.2f}")
print(f"Normalized PnL with Equal $100 Risk per R: +${norm_pnl_all:,.2f} (+${norm_pnl_all - df['pnl'].sum():,.2f} improvement!)")
print(f"Normalized PnL (Equal Risk + Filtering BB/News): +${norm_pnl_filtered:,.2f}")
