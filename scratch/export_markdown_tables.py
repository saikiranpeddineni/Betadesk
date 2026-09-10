import pandas as pd

df = pd.read_csv("scratch/exact_138_trades_ab_comparison.csv")

with open("scratch/exact_tables_formatted.md", "w") as f:
    for session, g in df.groupby("session"):
        orig_s = g["orig_pnl"].sum()
        fix_s = g["fix_pnl"].sum()
        delta_s = g["delta"].sum()
        f.write(f"\n### Session: {session} ({len(g)} Trades) | Before: ${orig_s:,.2f} | After: ${fix_s:,.2f} | Delta: ${delta_s:+,.2f}\n\n")
        f.write("| # | Time | Sym | Side | Strategy | Entry | Qty A | P&L A (Before) | Qty B | P&L B (After) | Delta | Execution Mechanism |\n")
        f.write("| :-: | :-: | :-- | :-: | :-- | -: | -: | -: | -: | -: | -: | :-- |\n")
        for _, r in g.iterrows():
            f.write(
                f"| {int(r['idx'])} | {r['entry_time']} | **{r['symbol']}** | {r['side'].upper()} | `{r['strategy']}` | "
                f"${r['entry_px']:.2f} | {int(r['orig_qty'])} | **${r['orig_pnl']:+,.2f}** | "
                f"{int(r['fix_qty'])} | **${r['fix_pnl']:+,.2f}** | **${r['delta']:+,.2f}** | {r['fix_status']} |\n"
            )

print("Generated scratch/exact_tables_formatted.md successfully!")
