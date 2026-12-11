"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import sqlite3
import json
import pandas as pd
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent

conn = sqlite3.connect(ROOT / "data" / "alphadesk.db")
c = conn.cursor()

# 1. Check equity snapshots
c.execute("SELECT ts, equity, cash FROM equity_snapshots WHERE ts >= '2026-11-05' AND ts < '2026-11-06' ORDER BY ts ASC")
snaps = c.fetchall()
print(f"Equity snapshots on Nov 5: {len(snaps)}")
if snaps:
    df_snaps = pd.DataFrame(snaps, columns=['ts', 'equity', 'cash'])
    print(f"Start equity: {df_snaps.iloc[0]['equity']:.2f}")
    print(f"Peak equity: {df_snaps['equity'].max():.2f} at {df_snaps.loc[df_snaps['equity'].idxmax()]['ts']}")
    print(f"End equity: {df_snaps.iloc[-1]['equity']:.2f}")
    peak_diff = df_snaps['equity'].max() - df_snaps.iloc[0]['equity']
    end_diff = df_snaps.iloc[-1]['equity'] - df_snaps.iloc[0]['equity']
    print(f"Peak PnL: +${peak_diff:.2f}")
    print(f"End PnL: +${end_diff:.2f}")
    print(f"Giveback: -${(df_snaps['equity'].max() - df_snaps.iloc[-1]['equity']):.2f}")

# 2. Cumulative Realized PnL from trades on Nov 5
c.execute("SELECT exit_at, symbol, pnl, payload FROM trades WHERE exit_at >= '2026-11-05' AND exit_at < '2026-11-06' AND mode = 'paper' ORDER BY exit_at ASC")
trades = c.fetchall()
print(f"\nTotal trades on Nov 5: {len(trades)}")
cum_pnl = 0.0
peak_cum_pnl = 0.0
peak_time = None
trade_history = []
for t in trades:
    cum_pnl += t[2]
    trade_history.append((t[0], t[1], t[2], cum_pnl))
    if cum_pnl > peak_cum_pnl:
        peak_cum_pnl = cum_pnl
        peak_time = t[0]

print(f"Trade Cumulative Peak PnL: +${peak_cum_pnl:.2f} at {peak_time}")
print(f"Final Cumulative PnL in DB: +${cum_pnl:.2f}")

# Print timeline of trades around peak
print("\n--- Trade Cumulative PnL Timeline ---")
for t in trade_history:
    print(f"{t[0]} | {t[1]:<5} | PnL: {t[2]:+9.2f} | CumPnL: {t[3]:+9.2f}")

# 3. Check App Settings
c.execute("SELECT key, value FROM app_settings WHERE key IN ('risk_config', 'paper:risk_config')")
for k, v in c.fetchall():
    print(f"\nSetting '{k}':")
    parsed = json.loads(v)
    for p_k in ['enable_daily_profit_lock', 'daily_profit_target_pct', 'daily_profit_lock_arm_pct', 'daily_profit_lock_arm_dollars', 'daily_profit_lock_giveback_pct']:
        print(f"  {p_k}: {parsed.get(p_k)}")

with open(ROOT / "backend" / "app" / "presets" / "active_settings.json") as f:
    act = json.load(f)
print("\nactive_settings.json:")
for p_k in ['enable_daily_profit_lock', 'daily_profit_target_pct', 'daily_profit_lock_arm_pct', 'daily_profit_lock_arm_dollars', 'daily_profit_lock_giveback_pct']:
    print(f"  {p_k}: {act.get('risk_config', {}).get(p_k)}")
