import pandas as pd
from pathlib import Path

REPO_ROOT = Path("c:/Users/peddi/Desktop/Bots/Betadesk")
df = pd.read_csv(REPO_ROOT / "scratch" / "backtest_last_10_days_trades.csv")
df['entry_dt'] = pd.to_datetime(df['entry_time'])
df['hour'] = df['entry_dt'].dt.hour

base_pnl = df['pnl'].sum()
print(f"Baseline PnL (All 589 trades): ${base_pnl:,.2f} | Win Rate: {(df['pnl']>0).mean()*100:.1f}% | PF: {df[df['pnl']>0]['pnl'].sum() / abs(df[df['pnl']<0]['pnl'].sum()):.2f}")

# 1. Disable failing counter-trend strategies (vwap_reversion & trend_pullback)
c1 = df[~df['strategy'].isin(['vwap_reversion', 'trend_pullback'])]
pf1 = c1[c1['pnl']>0]['pnl'].sum() / abs(c1[c1['pnl']<0]['pnl'].sum())
print(f"1. Remove vwap_reversion & trend_pullback: ${c1['pnl'].sum():,.2f} | Trades: {len(c1)} | WR: {(c1['pnl']>0).mean()*100:.1f}% | PF: {pf1:.2f}")

# 2. Midday Lull Block (Skip entries between 11:00 and 13:00 ET)
c2 = c1[~c1['hour'].isin([11, 12])]
pf2 = c2[c2['pnl']>0]['pnl'].sum() / abs(c2[c2['pnl']<0]['pnl'].sum())
print(f"2. + Midday Lull Block (11:00-13:00 ET):  ${c2['pnl'].sum():,.2f} | Trades: {len(c2)} | WR: {(c2['pnl']>0).mean()*100:.1f}% | PF: {pf2:.2f}")

# 3. Exclude Top 5 Whipsaw Tickers
bad_tickers = ['MRVL', 'HOOD', 'NBIS', 'AAOI', 'META']
c3 = c2[~c2['symbol'].isin(bad_tickers)]
pf3 = c3[c3['pnl']>0]['pnl'].sum() / abs(c3[c3['pnl']<0]['pnl'].sum())
print(f"3. + Exclude 5 Whipsaw Tickers:         ${c3['pnl'].sum():,.2f} | Trades: {len(c3)} | WR: {(c3['pnl']>0).mean()*100:.1f}% | PF: {pf3:.2f}")

# 4. Top 4 Trend/Breakout Alpha Strategies Only (gap_and_go, relative_strength, momentum, bb_squeeze)
c4 = df[df['strategy'].isin(['gap_and_go', 'relative_strength', 'momentum', 'bb_squeeze'])]
pf4 = c4[c4['pnl']>0]['pnl'].sum() / abs(c4[c4['pnl']<0]['pnl'].sum())
print(f"4. Focus on Core 4 Alpha Strategies:     ${c4['pnl'].sum():,.2f} | Trades: {len(c4)} | WR: {(c4['pnl']>0).mean()*100:.1f}% | PF: {pf4:.2f}")

# 5. Core 4 Alpha Strategies + Exclude 5 Whipsaw Tickers
c5 = c4[~c4['symbol'].isin(bad_tickers)]
pf5 = c5[c5['pnl']>0]['pnl'].sum() / abs(c5[c5['pnl']<0]['pnl'].sum())
print(f"5. Core 4 + Exclude 5 Whipsaw Tickers:   ${c5['pnl'].sum():,.2f} | Trades: {len(c5)} | WR: {(c5['pnl']>0).mean()*100:.1f}% | PF: {pf5:.2f}")

# 6. Core 4 + Midday Block + Exclude Whipsaw
c6 = c5[~c5['hour'].isin([11, 12])]
pf6 = c6[c6['pnl']>0]['pnl'].sum() / abs(c6[c6['pnl']<0]['pnl'].sum())
print(f"6. Core 4 + Midday Block + Ticker Filter: ${c6['pnl'].sum():,.2f} | Trades: {len(c6)} | WR: {(c6['pnl']>0).mean()*100:.1f}% | PF: {pf6:.2f}")
