import pandas as pd
import numpy as np
from pathlib import Path

REPO_ROOT = Path("c:/Users/peddi/Desktop/Bots/Betadesk")
df = pd.read_csv(REPO_ROOT / "scratch" / "backtest_last_10_days_trades.csv")

print("=" * 80)
print("1. DETAILED STRATEGY METRICS (WIN/LOSS SIZE & EXPECTANCY)")
print("=" * 80)
for strat, g in df.groupby("strategy"):
    wins = g[g['pnl'] > 0]
    losses = g[g['pnl'] <= 0]
    avg_win = wins['pnl'].mean() if not wins.empty else 0
    avg_loss = losses['pnl'].mean() if not losses.empty else 0
    win_rate = len(wins) / len(g) * 100
    profit_factor = wins['pnl'].sum() / abs(losses['pnl'].sum()) if not losses.empty and losses['pnl'].sum() != 0 else 999
    expectancy = (win_rate/100 * avg_win) + ((1 - win_rate/100) * avg_loss)
    print(f"Strategy: {strat:<18} | Trades: {len(g):<3} | WR: {win_rate:5.1f}% | Avg Win: {avg_win:6.2f} | Avg Loss: {avg_loss:6.2f} | PF: {profit_factor:4.2f} | Exp: {expectancy:6.2f} | Net: {g['pnl'].sum():8.2f}")

print("\n" + "=" * 80)
print("2. EXIT REASONS PER LOSING STRATEGY")
print("=" * 80)
for strat in ['trend_pullback', 'vwap_reversion', 'rsi2_reversion', 'gap_and_go', 'relative_strength']:
    print(f"\n--- {strat} Exit Reasons ---")
    g = df[df['strategy'] == strat]
    exits = g.groupby("exit_reason").agg(
        count=("pnl", "count"),
        total_pnl=("pnl", "sum"),
        avg_pnl=("pnl", "mean"),
        win_rate=("pnl", lambda s: (s > 0).mean() * 100)
    ).reset_index()
    print(exits.sort_values(by="count", ascending=False).to_string(index=False))

print("\n" + "=" * 80)
print("3. TIME OF DAY ANALYSIS (ENTRY HOUR)")
print("=" * 80)
df['entry_dt'] = pd.to_datetime(df['entry_time'])
df['hour'] = df['entry_dt'].dt.hour
hourly = df.groupby('hour').agg(
    trades=('pnl', 'count'),
    wins=('pnl', lambda s: (s > 0).sum()),
    win_rate=('pnl', lambda s: (s > 0).mean() * 100),
    total_pnl=('pnl', 'sum'),
    avg_pnl=('pnl', 'mean')
).reset_index()
print(hourly.to_string(index=False))

print("\n" + "=" * 80)
print("4. TICKER PROFILE (WINNERS VS LOSERS)")
print("=" * 80)
ticker_pnl = df.groupby('symbol')['pnl'].sum().sort_values()
print("Top 5 worst tickers total loss:", ticker_pnl.head(5).sum())
print("Top 5 best tickers total gain:", ticker_pnl.tail(5).sum())
print("All other tickers combined:", ticker_pnl.iloc[5:-5].sum())
