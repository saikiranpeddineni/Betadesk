import pandas as pd

df = pd.read_csv("scratch/latest_code_vs_legacy_138_trades.csv")

with open("scratch/complete_138_trades_report.md", "w") as out:
    out.write("# Complete 138-Trade Audit: Latest Code vs. Legacy Recorded Execution\n\n")
    
    for sess, g in df.groupby("session"):
        orig_sum = g["orig_pnl"].sum()
        fix_sum = g["fix_pnl"].sum()
        delta_sum = fix_sum - orig_sum
        active = len(g[g["fix_qty"] > 0])
        suppressed = len(g[g["fix_qty"] == 0])
        orig_wins = (g["orig_pnl"] > 0).sum()
        fix_wins = (g["fix_pnl"] > 0).sum()

        out.write(f"## Session: {sess}\n")
        out.write(f"- **Legacy P&L**: **${orig_sum:,.2f}** ({orig_wins}/{len(g)} wins, {orig_wins/len(g)*100:.1f}%)\n")
        out.write(f"- **Latest Code P&L**: **${fix_sum:,.2f}** ({fix_wins}/{active} active wins, {fix_wins/active*100:.1f}% WR | {suppressed} toxic setups eliminated)\n")
        out.write(f"- **Session Delta**: **{'+' if delta_sum >= 0 else ''}${delta_sum:,.2f}**\n\n")
        
        out.write("| # | Time (ET) | Sym | Side | Strategy | Entry Px | Legacy Qty | Legacy P&L | Legacy Reason | Latest Qty | Latest Exit Px | Latest P&L | Delta P&L | Intelligence / Execution Status |\n")
        out.write("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n")

        for _, r in g.iterrows():
            idx = int(r["idx"])
            t_str = r["entry_time"]
            sym = r["symbol"]
            side = r["side"].upper()
            strat = r["strategy"]
            entry_px = f"${r['entry_px']:.2f}"
            orig_qty = int(r["orig_qty"]) if r["orig_qty"].is_integer() else f"{r['orig_qty']:.1f}"
            orig_pnl = f"${r['orig_pnl']:,.2f}"
            orig_reason = r["orig_reason"]
            
            fix_qty = int(r["fix_qty"]) if r["fix_qty"].is_integer() else f"{r['fix_qty']:.1f}"
            fix_exit_px = f"${r['fix_exit_px']:.2f}" if r["fix_qty"] > 0 else "-"
            fix_pnl = f"${r['fix_pnl']:,.2f}"
            delta_val = r["delta"]
            delta_str = f"{'+' if delta_val >= 0 else ''}${delta_val:,.2f}"
            status = r["fix_status"]

            out.write(f"| {idx} | {t_str} | **{sym}** | {side} | `{strat}` | {entry_px} | {orig_qty} | {orig_pnl} | {orig_reason} | {fix_qty} | {fix_exit_px} | **{fix_pnl}** | **{delta_str}** | {status} |\n")
        
        out.write("\n\n")

print("Report generated successfully: scratch/complete_138_trades_report.md")
