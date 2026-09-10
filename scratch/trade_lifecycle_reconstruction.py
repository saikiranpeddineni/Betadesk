import sqlite3
import json
import pandas as pd
from datetime import datetime

con_alpha = sqlite3.connect("data/alphadesk.db")

# Inspect trades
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

df = pd.DataFrame(trades)

# Inspect all orders on 2026-08-31
orders_raw = con_alpha.execute("SELECT id, ts, mode, payload FROM orders WHERE ts >= '2026-08-31' ORDER BY ts").fetchall()
orders = []
for r in orders_raw:
    d = json.loads(r[3]) if r[3] else {}
    d["db_id"] = r[0]
    d["ts"] = r[1]
    d["mode"] = r[2]
    orders.append(d)
df_orders = pd.DataFrame(orders)

print("=== ALL ORDERS ON 2026-08-31 ===")
for idx, o in enumerate(orders):
    print(f"Order #{idx+1:02d} | TS: {o.get('created_at', o.get('ts'))} | Sym: {o.get('symbol')} | Side: {o.get('side')} | Qty: {o.get('qty')} | Type: {o.get('order_type')} | Fill: ${o.get('filled_avg_price')} | Status: {o.get('status')} | Tag: {o.get('client_order_id', '')}")

# Group exits by (symbol, side, strategy, entry_at)
grouped = {}
for t in trades:
    key = (t["symbol"], t.get("side"), t.get("strategy"), t.get("entry_at"))
    if key not in grouped:
        grouped[key] = []
    grouped[key].append(t)

print("\n================================================================================")
print("             PARENT TRADE CAMPAIGN RECONSTRUCTION (14 Distinct Positions)")
print("================================================================================")

campaigns = []
for (sym, side, strat, entry_at), exits in grouped.items():
    total_qty = sum(e.get("qty", 0) for e in exits)
    total_pnl = sum(e.get("pnl", 0) for e in exits)
    entry_p = exits[0].get("entry_price", 0)
    basis = total_qty * entry_p
    pnl_pct = (total_pnl / basis * 100) if basis != 0 else 0
    exit_times = [e["exit_at"] for e in exits]
    exit_reasons = [e.get("exit_reason", "") for e in exits]
    
    first_exit = exits[0]["exit_at"]
    last_exit = exits[-1]["exit_at"]
    
    dur_str = "N/A"
    try:
        t_in = datetime.fromisoformat(entry_at.replace("Z", "+00:00"))
        t_out = datetime.fromisoformat(last_exit.replace("Z", "+00:00"))
        dur_mins = (t_out - t_in).total_seconds() / 60
        dur_str = f"{dur_mins:.1f}m"
    except Exception:
        pass
        
    campaigns.append({
        "Symbol": sym,
        "Side": side,
        "Strategy": strat,
        "EntryAt": entry_at,
        "EntryPrice": entry_p,
        "TotalQty": total_qty,
        "Basis": basis,
        "ExitsCount": len(exits),
        "NetPnL": total_pnl,
        "PnLPct": pnl_pct,
        "Duration": dur_str,
        "ExitSequence": " -> ".join([f"{e.get('exit_reason')} (${e.get('pnl'):.1f})" for e in exits])
    })

df_camp = pd.DataFrame(campaigns)

print(f"\nTotal Position Campaigns: {len(df_camp)}")
camp_wins = df_camp[df_camp["NetPnL"] > 0]
camp_loss = df_camp[df_camp["NetPnL"] < 0]
camp_be = df_camp[df_camp["NetPnL"] == 0]

print(f"Winning Positions:  {len(camp_wins)} ({len(camp_wins)/len(df_camp)*100:.1f}%) | Total Win: ${camp_wins['NetPnL'].sum():,.2f} | Avg Win: ${camp_wins['NetPnL'].mean():,.2f}")
print(f"Losing Positions:   {len(camp_loss)} ({len(camp_loss)/len(df_camp)*100:.1f}%) | Total Loss: ${camp_loss['NetPnL'].sum():,.2f} | Avg Loss: ${camp_loss['NetPnL'].mean():,.2f}")
print(f"Breakeven Positions:{len(camp_be)} ({len(camp_be)/len(df_camp)*100:.1f}%)")
print(f"Campaign Win/Loss Ratio: {len(camp_wins)}W / {len(camp_loss)}L (Win Rate: {len(camp_wins)/len(df_camp)*100:.1f}%)")
print(f"Campaign Profit Factor:  {abs(camp_wins['NetPnL'].sum() / camp_loss['NetPnL'].sum()):.2f}")
print(f"Campaign Payoff Ratio:   {abs(camp_wins['NetPnL'].mean() / camp_loss['NetPnL'].mean()):.2f}")

print("\n--- POSITION CAMPAIGNS SUMMARY TABLE ---")
print(df_camp[["Symbol", "Side", "Strategy", "Basis", "ExitsCount", "Duration", "NetPnL", "PnLPct"]].to_string(index=False))

print("\n--- DEEP DIVE INTO EACH CAMPAIGN ---")
for idx, c in df_camp.iterrows():
    print(f"\nCampaign #{idx+1:02d}: {c['Symbol']} ({c['Side'].upper()}) via {c['Strategy']}")
    print(f"  Entry: {c['EntryAt']} @ ${c['EntryPrice']:.4f} | Total Qty: {c['TotalQty']:.0f} | Basis: ${c['Basis']:,.2f} | Duration: {c['Duration']}")
    print(f"  Net PnL: ${c['NetPnL']:,.2f} ({c['PnLPct']:+.2f}%)")
    print(f"  Exit Flow: {c['ExitSequence']}")
