import pandas as pd

df = pd.read_csv('scratch/forensic_20260908_trades.csv')
print("=== SUMMARY METRICS ===")
pnl = df['pnl'].sum()
wins = df[df['pnl'] > 0]
losses = df[df['pnl'] < 0]
print(f"Total Trades: {len(df)}")
print(f"Net PnL: ${pnl:,.2f}")
print(f"Wins: {len(wins)} (${wins['pnl'].sum():,.2f})")
print(f"Losses: {len(losses)} (${losses['pnl'].sum():,.2f})")
print(f"Win Rate: {len(wins)/len(df)*100:.2f}%")
print(f"Profit Factor: {wins['pnl'].sum()/abs(losses['pnl'].sum()):.2f}")
print(f"Avg Win: ${wins['pnl'].mean():,.2f}")
print(f"Avg Loss: ${losses['pnl'].mean():,.2f}")
print(f"Win/Loss Ratio: {wins['pnl'].mean()/abs(losses['pnl'].mean()):.2f}")
print(f"Expectancy: ${df['pnl'].mean():,.2f}")

print("\n=== STRATEGY BREAKDOWN ===")
strat = df.groupby('strategy').agg(
    n=('pnl', 'count'),
    win=('pnl', lambda x: (x > 0).sum()),
    loss=('pnl', lambda x: (x < 0).sum()),
    net=('pnl', 'sum'),
    gw=('pnl', lambda x: x[x>0].sum()),
    gl=('pnl', lambda x: abs(x[x<0].sum())),
    avg=('pnl', 'mean'),
    avgr=('r_multiple', 'mean')
)
strat['wr%'] = (strat['win'] / strat['n'] * 100).round(1)
strat['pf'] = (strat['gw'] / strat['gl']).round(2)
print(strat[['n', 'win', 'loss', 'wr%', 'net', 'pf', 'avg', 'avgr']].to_string())

print("\n=== EXIT REASONS ===")
exits = df.groupby('exit_reason').agg(
    n=('pnl', 'count'),
    win=('pnl', lambda x: (x > 0).sum()),
    loss=('pnl', lambda x: (x < 0).sum()),
    net=('pnl', 'sum'),
    avg=('pnl', 'mean')
)
print(exits.to_string())
