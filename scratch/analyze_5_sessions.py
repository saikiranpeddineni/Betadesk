import asyncio
import sys
import os
import json
import sqlite3
import pandas as pd
from datetime import datetime, UTC
from zoneinfo import ZoneInfo

sys.path.insert(0, "backend")

from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider

ET = ZoneInfo("America/New_York")

con = sqlite3.connect("data/alphadesk.db")

# Query all trades from the last 5 sessions (>= 2026-08-24)
query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-24' 
ORDER BY exit_at
"""
rows = con.execute(query).fetchall()

parsed_trades = []
for r in rows:
    t_id, exit_at, symbol, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    d["id"] = t_id
    d["exit_at"] = exit_at
    d["session_date"] = exit_at[:10]
    d["symbol"] = symbol
    d["pnl"] = pnl
    d["mode"] = mode
    parsed_trades.append(d)

df = pd.DataFrame(parsed_trades)

print("="*95)
print("             5-SESSION CROSS-DATA FORENSIC AUDIT (2026-08-24 TO 2026-08-31)")
print("="*95)

print(f"\nTotal Realized Trade Exits: {len(df)}")
sessions = sorted(df["session_date"].unique(), reverse=True)
print(f"Sessions Analyzed ({len(sessions)} days): {sessions}")

# 1. Session-by-Session Summary
session_rows = []
for s in sorted(sessions):
    sdf = df[df["session_date"] == s]
    wins = sdf[sdf["pnl"] > 0]
    losses = sdf[sdf["pnl"] < 0]
    be = sdf[sdf["pnl"] == 0]
    gp = wins["pnl"].sum()
    gl = losses["pnl"].sum()
    net = sdf["pnl"].sum()
    pf = abs(gp / gl) if gl != 0 else (float("inf") if gp > 0 else 0.0)
    avg_w = wins["pnl"].mean() if len(wins) > 0 else 0
    avg_l = losses["pnl"].mean() if len(losses) > 0 else 0
    payoff = abs(avg_w / avg_l) if avg_l != 0 else 0
    
    session_rows.append({
        "Date": s,
        "Exits": len(sdf),
        "Wins": len(wins),
        "Losses": len(losses),
        "BE": len(be),
        "Win%": f"{len(wins)/len(sdf)*100:.1f}%",
        "GrossWin": f"${gp:,.2f}",
        "GrossLoss": f"${gl:,.2f}",
        "NetPnL": f"${net:,.2f}",
        "AvgWin": f"${avg_w:.2f}",
        "AvgLoss": f"${avg_l:.2f}",
        "Payoff": f"{payoff:.2f}",
        "PF": f"{pf:.2f}"
    })

print("\n--- 1. SESSION-BY-SESSION SCOREBOARD ---")
print(pd.DataFrame(session_rows).to_string(index=False))

# Aggregate stats across all 5 sessions
all_wins = df[df["pnl"] > 0]
all_losses = df[df["pnl"] < 0]
all_be = df[df["pnl"] == 0]
all_gp = all_wins["pnl"].sum()
all_gl = all_losses["pnl"].sum()
all_net = df["pnl"].sum()
all_pf = abs(all_gp / all_gl) if all_gl != 0 else float("inf")
all_avg_w = all_wins["pnl"].mean() if len(all_wins) > 0 else 0
all_avg_l = all_losses["pnl"].mean() if len(all_losses) > 0 else 0

print(f"\n--- CUMULATIVE 5-SESSION PERFORMANCE ---")
print(f"  Total Realized Exits: {len(df)}")
print(f"  Winning Exits:        {len(all_wins)} ({len(all_wins)/len(df)*100:.1f}%) | Gross Profit: ${all_gp:,.2f}")
print(f"  Losing Exits:         {len(all_losses)} ({len(all_losses)/len(df)*100:.1f}%) | Gross Loss:   ${all_gl:,.2f}")
print(f"  Breakeven Exits:      {len(all_be)} ({len(all_be)/len(df)*100:.1f}%)")
print(f"  Cumulative Net PnL:   ${all_net:,.2f}")
print(f"  Overall Win Rate:     {len(all_wins)/len(df)*100:.1f}%")
print(f"  Overall Profit Factor:{all_pf:.2f}")
print(f"  Overall Average Win:  ${all_avg_w:.2f}")
print(f"  Overall Average Loss: ${all_avg_l:.2f}")
print(f"  Overall Payoff Ratio: {abs(all_avg_w/all_avg_l):.2f} (Losses are {abs(all_avg_l/all_avg_w):.2f}x larger than Wins!)")

# 2. Strategy Breakdown across 5 sessions
print("\n--- 2. STRATEGY BREAKDOWN ACROSS LAST 5 SESSIONS ---")
strat_rows = []
for strat, grp in df.groupby("strategy"):
    w = grp[grp["pnl"] > 0]
    l = grp[grp["pnl"] < 0]
    sgp = w["pnl"].sum()
    sgl = l["pnl"].sum()
    spf = abs(sgp / sgl) if sgl != 0 else (float("inf") if sgp > 0 else 0.0)
    strat_rows.append({
        "Strategy": strat,
        "Trades": len(grp),
        "Wins": len(w),
        "Losses": len(l),
        "Win%": f"{len(w)/len(grp)*100:.1f}%",
        "GrossWin": f"${sgp:,.2f}",
        "GrossLoss": f"${sgl:,.2f}",
        "NetPnL": f"${grp['pnl'].sum():,.2f}",
        "AvgPnL": f"${grp['pnl'].mean():.2f}",
        "PF": f"{spf:.2f}"
    })
print(pd.DataFrame(strat_rows).to_string(index=False))

# 3. Exit Reason Breakdown across 5 sessions
print("\n--- 3. EXIT REASON BREAKDOWN ACROSS LAST 5 SESSIONS ---")
exit_rows = []
for ex, grp in df.groupby("exit_reason"):
    w = grp[grp["pnl"] > 0]
    l = grp[grp["pnl"] < 0]
    exit_rows.append({
        "Exit Reason": ex,
        "Count": len(grp),
        "Wins": len(w),
        "Losses": len(l),
        "Total PnL": f"${grp['pnl'].sum():,.2f}",
        "Avg PnL": f"${grp['pnl'].mean():.2f}",
        "Min PnL": f"${grp['pnl'].min():.2f}",
        "Max PnL": f"${grp['pnl'].max():.2f}"
    })
print(pd.DataFrame(exit_rows).to_string(index=False))

# 4. Campaign Reconstruction (Parent Positions) across 5 sessions
grouped = {}
for t in parsed_trades:
    key = (t["session_date"], t["symbol"], t.get("side"), t.get("strategy"), t.get("entry_at"))
    if key not in grouped:
        grouped[key] = []
    grouped[key].append(t)

campaigns = []
for (s_date, sym, side, strat, entry_at), exits in grouped.items():
    total_qty = sum(e.get("qty", 0) for e in exits)
    total_pnl = sum(e.get("pnl", 0) for e in exits)
    entry_p = exits[0].get("entry_price", 0)
    basis = total_qty * entry_p
    pnl_pct = (total_pnl / basis * 100) if basis != 0 else 0
    first_exit = exits[0]["exit_at"]
    last_exit = exits[-1]["exit_at"]
    
    dur_mins = 0.0
    try:
        t_in = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
        t_out = datetime.fromisoformat(last_exit.replace("Z", "+00:00"))
        dur_mins = (t_out - t_in).total_seconds() / 60.0
    except Exception:
        pass
        
    campaigns.append({
        "Date": s_date,
        "Symbol": sym,
        "Side": side,
        "Strategy": strat,
        "Basis": basis,
        "Qty": total_qty,
        "EntryPx": entry_p,
        "Exits": len(exits),
        "NetPnL": total_pnl,
        "PnLPct": pnl_pct,
        "DurationMins": dur_mins,
        "ExitSequence": " -> ".join([f"{e.get('exit_reason')} (${e.get('pnl'):.1f})" for e in exits])
    })

df_camp = pd.DataFrame(campaigns)

print(f"\n--- 4. PARENT POSITION CAMPAIGNS (5-Session Total: {len(df_camp)} positions) ---")
c_wins = df_camp[df_camp["NetPnL"] > 0]
c_loss = df_camp[df_camp["NetPnL"] < 0]
c_be = df_camp[df_camp["NetPnL"] == 0]
c_gp = c_wins["NetPnL"].sum()
c_gl = c_loss["NetPnL"].sum()
c_net = df_camp["NetPnL"].sum()
c_pf = abs(c_gp / c_gl) if c_gl != 0 else float("inf")
c_avg_w = c_wins["NetPnL"].mean() if len(c_wins) > 0 else 0
c_avg_l = c_loss["NetPnL"].mean() if len(c_loss) > 0 else 0

print(f"  Total Campaigns:      {len(df_camp)}")
print(f"  Winning Positions:    {len(c_wins)} ({len(c_wins)/len(df_camp)*100:.1f}%) | Gross Win: ${c_gp:,.2f} | Avg Win: ${c_avg_w:,.2f}")
print(f"  Losing Positions:     {len(c_loss)} ({len(c_loss)/len(df_camp)*100:.1f}%) | Gross Loss: ${c_gl:,.2f} | Avg Loss: ${c_avg_l:,.2f}")
print(f"  Breakeven Positions:  {len(c_be)} ({len(c_be)/len(df_camp)*100:.1f}%)")
print(f"  Campaign Win Rate:    {len(c_wins)/len(df_camp)*100:.1f}%")
print(f"  Campaign Profit Factor:{c_pf:.2f}")
print(f"  Campaign Payoff Ratio:{abs(c_avg_w/c_avg_l):.2f} (Average loser is {abs(c_avg_l/c_avg_w):.2f}x larger than average winner)")

