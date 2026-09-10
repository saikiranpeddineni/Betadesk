import sqlite3
import json
import pandas as pd

con_db = sqlite3.connect("data/alphadesk.db")
query = """
SELECT id, exit_at, symbol, pnl, payload 
FROM trades 
WHERE exit_at >= '2026-08-27' 
ORDER BY exit_at
"""
rows = con_db.execute(query).fetchall()

df_tape = pd.read_csv("scratch/forensic_138_trades_tape_audit.csv")

trade_details = []
for idx, r in enumerate(rows, 1):
    t_id, exit_at, sym, pnl, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    
    trade_details.append({
        "idx": idx,
        "symbol": sym,
        "strategy": d.get("strategy", ""),
        "side": d.get("side", ""),
        "entry_at": d.get("entry_at", ""),
        "exit_at": exit_at,
        "entry_price": d.get("entry_price", 0.0),
        "exit_price": d.get("exit_price", 0.0),
        "pnl": pnl,
        "pnl_pct": d.get("pnl_pct", 0.0),
        "r_multiple": d.get("r_multiple"),
        "reason": d.get("exit_reason", ""),
        "ml_conf": d.get("ml_confidence"),
        "vol_z": d.get("volume_z"),
        "facts": d.get("facts", {})
    })

df_d = pd.DataFrame(trade_details)
df_all = pd.merge(df_d, df_tape[["idx", "mfe_r", "mae_r", "dur_mins"]], on="idx")

df_ab = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")
df_all = pd.merge(df_all, df_ab[["idx", "fix_pnl", "fix_status"]], on="idx")

print("================================================================================")
print("             DEEP DIVE: ENTRY QUALITY AND FAILURE REASONS")
print("================================================================================")

# Check Sub-0.5R trades (Total immediate duds)
duds = df_all[df_all["mfe_r"] < 0.5]
print(f"Total Duds (MFE < 0.5R): {len(duds)} trades | Fix Loss: ${duds['fix_pnl'].sum():,.2f}")
print("Duds by strategy:")
print(duds["strategy"].value_counts())

# Check News Breakout trades
news = df_all[df_all["strategy"] == "news_breakout"]
print("\n--- ALL NEWS BREAKOUT TRADES ---")
for _, r in news.iterrows():
    print(f"  {r['entry_at'][:16]} {r['symbol']:<5} {r['side'].upper()} | Entry: ${r['entry_price']:.2f} Exit: ${r['exit_price']:.2f} | Orig PnL: ${r['pnl']:+7.2f} | Fix PnL: ${r['fix_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | Reason: {r['reason']}")

# Check Bear Momentum trades
bear = df_all[df_all["strategy"] == "bear_momentum"]
print("\n--- ALL BEAR MOMENTUM TRADES ---")
for _, r in bear.iterrows():
    print(f"  {r['entry_at'][:16]} {r['symbol']:<5} {r['side'].upper()} | Entry: ${r['entry_price']:.2f} Exit: ${r['exit_price']:.2f} | Orig PnL: ${r['pnl']:+7.2f} | Fix PnL: ${r['fix_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | Reason: {r['reason']}")

# Check ORB trades
orb = df_all[df_all["strategy"] == "orb"]
print("\n--- ORB STRATEGY OVERVIEW ---")
print(f"ORB Total: {len(orb)} trades | Fix PnL: ${orb['fix_pnl'].sum():,.2f} | MFE < 0.5R count: {len(orb[orb['mfe_r'] < 0.5])}")
print("ORB trades by entry hour:")
orb["hour"] = pd.to_datetime(orb["entry_at"]).dt.hour
print(orb.groupby("hour")["fix_pnl"].agg(["count", "sum", lambda x: (x > 0).mean()]))

# What happens if we disable news_breakout and bear_momentum?
clean_strats = df_all[~df_all["strategy"].isin(["news_breakout", "bear_momentum", "engine"])]
print(f"\n--- IF WE PRUNE THE TOXIC STRATEGIES (No news_breakout, bear_momentum, premarket engine) ---")
print(f"Trades: {len(clean_strats)} | Orig PnL: ${clean_strats['pnl'].sum():,.2f} | Fixed PnL: ${clean_strats['fix_pnl'].sum():,.2f}")

