import sqlite3
import json
import pandas as pd
from datetime import datetime

con_alpha = sqlite3.connect("data/alphadesk.db")
con_bars = sqlite3.connect("data/bars_cache.db")

# 1. Trades
trades_raw = con_alpha.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at >= '2026-08-31' ORDER BY exit_at").fetchall()
trades = []
for r in trades_raw:
    d = json.loads(r[5]) if r[5] else {}
    d["db_id"] = r[0]
    d["exit_at"] = r[1]
    d["symbol"] = r[2]
    d["pnl"] = r[3]
    d["mode"] = r[4]
    trades.append(d)

df_trades = pd.DataFrame(trades)

# 2. Orders
orders_raw = con_alpha.execute("SELECT id, ts, mode, payload FROM orders WHERE ts >= '2026-08-31' ORDER BY ts").fetchall()
orders = []
for r in orders_raw:
    d = json.loads(r[3]) if r[3] else {}
    d["db_id"] = r[0]
    d["ts"] = r[1]
    d["mode"] = r[2]
    orders.append(d)
df_orders = pd.DataFrame(orders)

# 3. Equity snapshots
equity_raw = con_alpha.execute("SELECT id, ts, mode, equity, cash FROM equity_snapshots WHERE ts >= '2026-08-31' ORDER BY ts").fetchall()
df_equity = pd.DataFrame(equity_raw, columns=["id", "ts", "mode", "equity", "cash"])

print("================================================================================")
print("             BETADESK DEEP FORENSIC SESSION ANALYSIS — 2026-08-31")
print("================================================================================")

print(f"\n1. EQUITY & CAPITAL DYNAMICS:")
if not df_equity.empty:
    start_eq = df_equity.iloc[0]["equity"]
    end_eq = df_equity.iloc[-1]["equity"]
    min_eq = df_equity["equity"].min()
    max_eq = df_equity["equity"].max()
    print(f"   Start Equity: ${start_eq:,.2f}")
    print(f"   End Equity:   ${end_eq:,.2f}")
    print(f"   Max Equity:   ${max_eq:,.2f}")
    print(f"   Min Equity:   ${min_eq:,.2f} (Max Drawdown: ${max_eq - min_eq:,.2f})")
    print(f"   Day Net Change: ${end_eq - start_eq:,.2f} ({((end_eq - start_eq)/start_eq)*100:.2f}%)")

print(f"\n2. OVERALL TRADE STATISTICS (Realized Exits):")
wins = df_trades[df_trades["pnl"] > 0]
losses = df_trades[df_trades["pnl"] < 0]
be = df_trades[df_trades["pnl"] == 0]
gp = wins["pnl"].sum()
gl = losses["pnl"].sum()
net = df_trades["pnl"].sum()
pf = abs(gp / gl) if gl != 0 else float("inf")
avg_w = wins["pnl"].mean() if len(wins) > 0 else 0
avg_l = losses["pnl"].mean() if len(losses) > 0 else 0

print(f"   Total Realized Exits: {len(df_trades)}")
print(f"   Net Realized PnL:     ${net:,.2f}")
print(f"   Winning Exits:        {len(wins)} ({len(wins)/len(df_trades)*100:.1f}%) | Gross Profit: ${gp:,.2f} | Avg Win: ${avg_w:,.2f}")
print(f"   Losing Exits:         {len(losses)} ({len(losses)/len(df_trades)*100:.1f}%) | Gross Loss:   ${gl:,.2f} | Avg Loss: ${avg_l:,.2f}")
print(f"   Breakeven Exits:      {len(be)} ({len(be)/len(df_trades)*100:.1f}%)")
print(f"   Profit Factor:        {pf:.2f}")
print(f"   Win/Loss Payoff Ratio:{abs(avg_w / avg_l) if avg_l != 0 else 0:.2f}")

print(f"\n3. STRATEGY BREAKDOWN:")
strat_rows = []
for strat, grp in df_trades.groupby("strategy"):
    w = grp[grp["pnl"] > 0]
    l = grp[grp["pnl"] < 0]
    b = grp[grp["pnl"] == 0]
    sgp = w["pnl"].sum()
    sgl = l["pnl"].sum()
    spf = abs(sgp / sgl) if sgl != 0 else (float("inf") if sgp > 0 else 0.0)
    strat_rows.append({
        "Strategy": strat,
        "Exits": len(grp),
        "Wins": len(w),
        "Losses": len(l),
        "BE": len(b),
        "Win%": f"{len(w)/len(grp)*100:.0f}%",
        "GrossWin": f"${sgp:.2f}",
        "GrossLoss": f"${sgl:.2f}",
        "NetPnL": f"${grp['pnl'].sum():.2f}",
        "AvgPnL": f"${grp['pnl'].mean():.2f}",
        "PF": f"{spf:.2f}"
    })
print(pd.DataFrame(strat_rows).to_string(index=False))

print(f"\n4. EXIT REASONS BREAKDOWN:")
exit_rows = []
for ex, grp in df_trades.groupby("exit_reason"):
    exit_rows.append({
        "Exit Reason": ex,
        "Count": len(grp),
        "Total PnL": f"${grp['pnl'].sum():.2f}",
        "Avg PnL": f"${grp['pnl'].mean():.2f}",
        "Max PnL": f"${grp['pnl'].max():.2f}",
        "Min PnL": f"${grp['pnl'].min():.2f}"
    })
print(pd.DataFrame(exit_rows).to_string(index=False))

print(f"\n5. DETAILED TRADE-BY-TRADE AUDIT WITH TAPE RECONSTRUCTION:")

# Check if bars exist for symbols on 2026-08-31
for idx, r in df_trades.iterrows():
    sym = r["symbol"]
    side = r.get("side", "N/A")
    strat = r.get("strategy", "N/A")
    entry_at = r.get("entry_at", "N/A")
    exit_at = r.get("exit_at", "N/A")
    entry_p = r.get("entry_price", 0.0)
    exit_p = r.get("exit_price", 0.0)
    qty = r.get("qty", 0.0)
    pnl = r.get("pnl", 0.0)
    pnl_pct = r.get("pnl_pct", 0.0)
    r_mult = r.get("r_multiple", "N/A")
    reason = r.get("exit_reason", "N/A")
    
    # Query bars in bars_cache.db for this symbol on 2026-08-31
    bars_q = con_bars.execute(
        "SELECT ts, open, high, low, close, volume FROM bars WHERE symbol = ? AND ts >= '2026-08-31' ORDER BY ts",
        (sym,)
    ).fetchall()
    
    post_exit_info = ""
    if bars_q:
        df_b = pd.DataFrame(bars_q, columns=["ts", "open", "high", "low", "close", "volume"])
        day_high = df_b["high"].max()
        day_low = df_b["low"].min()
        day_close = df_b.iloc[-1]["close"]
        
        # Look at bars after exit
        after_bars = df_b[df_b["ts"] >= exit_at[:19]]
        if not after_bars.empty:
            post_high = after_bars["high"].max()
            post_low = after_bars["low"].min()
            post_close = after_bars.iloc[-1]["close"]
            if side == "long":
                mfe = (post_high - entry_p) / entry_p * 100
                post_move = f"Post-Exit MFE (Max Favorable Exp): +{mfe:.2f}% (High: ${post_high:.2f}, EOD: ${post_close:.2f})"
            else:
                mfe = (entry_p - post_low) / entry_p * 100
                post_move = f"Post-Exit MFE (Max Favorable Exp): +{mfe:.2f}% (Low: ${post_low:.2f}, EOD: ${post_close:.2f})"
            post_exit_info = f"\n     -> Day Range: [${day_low:.2f} - ${day_high:.2f}] | {post_move}"
        else:
            post_exit_info = f"\n     -> Day Range: [${day_low:.2f} - ${day_high:.2f}]"
            
    print(f"\n[{idx+1:02d}] {sym} ({side.upper()}) | Strategy: {strat} | PnL: ${pnl:>8.2f} ({pnl_pct:>+6.2f}%) | R: {str(r_mult):>5}")
    print(f"     Entry: {entry_at} @ ${entry_p:.4f} (Qty: {qty:.0f}, Basis: ${entry_p*qty:,.2f})")
    print(f"     Exit:  {exit_at} @ ${exit_p:.4f} | Reason: {reason}")
    if post_exit_info:
        print(f"    {post_exit_info}")

