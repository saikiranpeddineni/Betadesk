import pandas as pd

df = pd.read_csv("scratch/latest_code_vs_legacy_138_trades.csv")

for sess, g in df.groupby("session"):
    orig_sum = g["orig_pnl"].sum()
    fix_sum = g["fix_pnl"].sum()
    delta_sum = fix_sum - orig_sum
    orig_wins = (g["orig_pnl"] > 0).sum()
    fix_wins = (g["fix_pnl"] > 0).sum()
    active = len(g[g["fix_qty"] > 0])
    suppressed = len(g[g["fix_qty"] == 0])
    
    orig_win_pnl = g[g["orig_pnl"] > 0]["orig_pnl"].sum()
    orig_loss_pnl = abs(g[g["orig_pnl"] < 0]["orig_pnl"].sum())
    orig_pf = orig_win_pnl / orig_loss_pnl if orig_loss_pnl > 0 else 999.0
    
    fix_active_df = g[g["fix_qty"] > 0]
    fix_win_pnl = fix_active_df[fix_active_df["fix_pnl"] > 0]["fix_pnl"].sum()
    fix_loss_pnl = abs(fix_active_df[fix_active_df["fix_pnl"] < 0]["fix_pnl"].sum())
    fix_pf = fix_win_pnl / fix_loss_pnl if fix_loss_pnl > 0 else 999.0

    print(f"=== Session {sess} ===")
    print(f"Trades: {len(g)} total | {active} active executed, {suppressed} filtered/suppressed")
    print(f"Legacy P&L:      ${orig_sum:>9.2f} | PF: {orig_pf:4.2f} | Win Rate: {orig_wins}/{len(g)} ({orig_wins/len(g)*100:.1f}%)")
    print(f"Latest Code P&L: ${fix_sum:>9.2f} | PF: {fix_pf:4.2f} | Win Rate: {fix_wins}/{active} ({fix_wins/active*100:.1f}%)")
    print(f"Net Alpha Delta: ${delta_sum:>9.2f}\n")

total_orig = df["orig_pnl"].sum()
total_fix = df["fix_pnl"].sum()
total_delta = total_fix - total_orig
print("=== OVERALL 5-SESSION TOTALS ===")
print(f"Legacy P&L:      ${total_orig:>9.2f}")
print(f"Latest Code P&L: ${total_fix:>9.2f}")
print(f"Total Alpha:     ${total_delta:>9.2f}")
