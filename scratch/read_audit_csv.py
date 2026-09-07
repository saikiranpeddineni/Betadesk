import pandas as pd

df = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")
print("=== 138-TRADE TAPE FORENSIC SUMMARY ===")
print("Total Trades:", len(df))
print("Total Net PnL: $", round(df["pnl"].sum(), 2))
print("Gross Profit: $", round(df[df["pnl"] > 0]["pnl"].sum(), 2))
print("Gross Loss: $", round(df[df["pnl"] < 0]["pnl"].sum(), 2))

print("\n=== TOP 15 RUNNER GIVEBACKS (SURRENDERED PEAK GAINS) ===")
gb = df.sort_values(by="giveback_r", ascending=False).head(15)
for _, r in gb.iterrows():
    print(f"#{r['idx']:02d} {r['session_date']} | {r['symbol']:<5} {r['side']:<5} ({r['strategy']:<16}) | MFE: +{r['mfe_r']:>5.2f}R (${r['mfe_px']:>6.2f}) -> Exit: {r['realized_r']:>5.2f}R (${r['exit_p']:>6.2f}) | PnL: ${r['pnl']:>8.2f} | Surrendered: {r['giveback_r']:>5.2f}R | {r['exit_reason'][:30]}")

print("\n=== TOP 10 SHAKEOUTS / STOP HUNTS (LAUNCHED >= +2R POST EXIT) ===")
sh = df[df["post_exit_peak_r"] >= 2.0].sort_values(by="post_exit_peak_r", ascending=False).head(10)
for _, r in sh.iterrows():
    print(f"#{r['idx']:02d} {r['session_date']} | {r['symbol']:<5} {r['side']:<5} ({r['strategy']:<16}) | Exit: {r['realized_r']:>5.2f}R (PnL: ${r['pnl']:>8.2f}) | Post-Exit Ran: +{r['post_exit_peak_r']:>5.2f}R (PeakPx: ${r['post_exit_peak_px']:>6.2f}) | {r['exit_reason'][:30]}")

print("\n=== LOSS ANALYSIS BY DURATION ===")
df["dur_bracket"] = pd.cut(df["dur_mins"], bins=[-1, 2, 5, 15, 60, 9999], labels=["<2m", "2-5m", "5-15m", "15-60m", ">60m"])
for b, g in df.groupby("dur_bracket", observed=False):
    net = g["pnl"].sum()
    w = len(g[g["pnl"] > 0])
    l = len(g[g["pnl"] < 0])
    print(f"Duration: {b:<8} | Trades: {len(g):2d} (W:{w:2d} L:{l:2d}) | Net: ${net:>9.2f} | Avg PnL: ${g['pnl'].mean():>6.2f} | Avg MFE: +{g['mfe_r'].mean():.2f}R | Avg MAE: {g['mae_r'].mean():.2f}R")

print("\n=== PERFORMANCE BY SIZING BASIS ===")
df["size_bracket"] = pd.cut(df["basis"], bins=[0, 10000, 15000, 20000, 30000], labels=["<$10k", "$10k-$15k", "$15k-$20k", "$20k-$25k"])
for b, g in df.groupby("size_bracket", observed=False):
    net = g["pnl"].sum()
    w = len(g[g["pnl"] > 0])
    l = len(g[g["pnl"] < 0])
    print(f"Basis: {b:<10} | Trades: {len(g):2d} (W:{w:2d} L:{l:2d}) | Net: ${net:>9.2f} | Avg PnL: ${g['pnl'].mean():>6.2f}")
