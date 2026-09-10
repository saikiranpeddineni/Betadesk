import pandas as pd
import glob
import json

print("=== SWEEP RESULTS SUMMARY ===")
try:
    df_sr = pd.read_csv("scratch/sweep_results.csv")
    print(df_sr.to_string())
except Exception as e:
    print("Error reading sweep_results.csv:", e)

try:
    df_sc = pd.read_csv("scratch/sweep_screen.csv")
    print("\n=== SWEEP SCREEN ===")
    print(df_sc.to_string())
except Exception as e:
    print("Error reading sweep_screen.csv:", e)

# Inspect sweep trade files
for f in glob.glob("scratch/sweep__*_trades.csv"):
    df_t = pd.read_csv(f)
    net_pnl = df_t["pnl"].sum()
    win_rate = (df_t["pnl"] > 0).mean() * 100
    gp = df_t[df_t["pnl"] > 0]["pnl"].sum()
    gl = df_t[df_t["pnl"] < 0]["pnl"].sum()
    pf = abs(gp / gl) if gl != 0 else float("inf")
    print(f"\nFile: {f}")
    print(f"  Trades: {len(df_t)} | Net PnL: ${net_pnl:,.2f} | Win%: {win_rate:.1f}% | PF: {pf:.2f} | GP: ${gp:,.2f} | GL: ${gl:,.2f}")
