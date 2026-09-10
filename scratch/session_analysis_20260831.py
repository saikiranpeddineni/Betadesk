import sqlite3
import json
import pandas as pd
from datetime import datetime

con = sqlite3.connect("data/alphadesk.db")
rows = con.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at >= '2026-08-31' ORDER BY exit_at").fetchall()

parsed_trades = []
for r in rows:
    t_id, exit_at, symbol, pnl, mode, payload_str = r
    data = json.loads(payload_str) if payload_str else {}
    data["id"] = t_id
    data["exit_at"] = exit_at
    data["symbol"] = symbol
    data["pnl"] = pnl
    data["mode"] = mode
    parsed_trades.append(data)

df = pd.DataFrame(parsed_trades)
print(f"==================================================")
print(f"SESSION ANALYSIS: 2026-08-31")
print(f"==================================================")
print(f"Total Trades: {len(df)}")
if len(df) == 0:
    print("No trades found for 2026-08-31.")
    exit(0)

wins = df[df["pnl"] > 0]
losses = df[df["pnl"] < 0]
be = df[df["pnl"] == 0]

gross_profit = wins["pnl"].sum()
gross_loss = losses["pnl"].sum()
net_pnl = df["pnl"].sum()
win_rate = (len(wins) / len(df)) * 100
profit_factor = abs(gross_profit / gross_loss) if gross_loss != 0 else float("inf")
avg_win = wins["pnl"].mean() if len(wins) > 0 else 0
avg_loss = losses["pnl"].mean() if len(losses) > 0 else 0
win_loss_ratio = abs(avg_win / avg_loss) if avg_loss != 0 else float("inf")

print(f"Net PnL:        ${net_pnl:>10.2f}")
print(f"Gross Profit:   ${gross_profit:>10.2f} ({len(wins)} trades)")
print(f"Gross Loss:     ${gross_loss:>10.2f} ({len(losses)} trades)")
print(f"Breakeven:      ${0.0:>10.2f} ({len(be)} trades)")
print(f"Win Rate:       {win_rate:>10.1f}%")
print(f"Profit Factor:  {profit_factor:>10.2f}")
print(f"Average Win:    ${avg_win:>10.2f}")
print(f"Average Loss:   ${avg_loss:>10.2f}")
print(f"Win/Loss Payoff:{win_loss_ratio:>10.2f}")

print("\n--- PERFORMANCE BY STRATEGY ---")
strat_summary = []
for strat, grp in df.groupby("strategy"):
    s_wins = grp[grp["pnl"] > 0]
    s_losses = grp[grp["pnl"] < 0]
    s_gp = s_wins["pnl"].sum()
    s_gl = s_losses["pnl"].sum()
    s_pf = abs(s_gp / s_gl) if s_gl != 0 else float("inf")
    strat_summary.append({
        "Strategy": strat,
        "Trades": len(grp),
        "Wins": len(s_wins),
        "Losses": len(s_losses),
        "WinRate%": round(len(s_wins) / len(grp) * 100, 1),
        "GrossWin": round(s_gp, 2),
        "GrossLoss": round(s_gl, 2),
        "NetPnL": round(grp["pnl"].sum(), 2),
        "AvgPnL": round(grp["pnl"].mean(), 2),
        "PF": round(s_pf, 2)
    })
print(pd.DataFrame(strat_summary).to_string(index=False))

print("\n--- PERFORMANCE BY EXIT REASON ---")
exit_summary = []
for ex, grp in df.groupby("exit_reason"):
    exit_summary.append({
        "Exit Reason": ex,
        "Trades": len(grp),
        "Net PnL": round(grp["pnl"].sum(), 2),
        "Avg PnL": round(grp["pnl"].mean(), 2)
    })
print(pd.DataFrame(exit_summary).to_string(index=False))

print("\n--- COMPLETE TRADE LOG (CHRONOLOGICAL) ---")
for idx, row in df.iterrows():
    entry_at = row.get('entry_at', 'N/A')
    entry_price = row.get('entry_price', 0.0)
    exit_price = row.get('exit_price', 0.0)
    qty = row.get('qty', 0.0)
    side = row.get('side', 'N/A')
    strat = row.get('strategy', 'N/A')
    cost_basis = entry_price * qty
    pnl_pct = row.get('pnl_pct', 0.0)
    r_mult = row.get('r_multiple', 'N/A')
    ex_reason = row.get('exit_reason', 'N/A')
    
    # Calculate duration
    dur_str = "N/A"
    try:
        t_in = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
        t_out = datetime.fromisoformat(row['exit_at'].replace("Z", "+00:00"))
        dur_mins = (t_out - t_in).total_seconds() / 60
        dur_str = f"{dur_mins:.1f}m"
    except Exception:
        pass
        
    print(f"#{idx+1:02d} | {row['symbol']:<5} {side:<5} | Strat: {strat:<18} | Qty: {qty:>6.0f} | Basis: ${cost_basis:>9.2f} | In: ${entry_price:>7.2f} -> Out: ${exit_price:>7.2f} | Dur: {dur_str:>6} | PnL: ${row['pnl']:>8.2f} ({pnl_pct:>6.2f}%) | R: {str(r_mult):>5} | Reason: {ex_reason}")
