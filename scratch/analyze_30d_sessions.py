import pandas as pd
import numpy as np

df_live = pd.read_csv("scratch/sweep__LIVE_now_trades.csv")
df_combo = pd.read_csv("scratch/sweep__COMBO2_trades.csv")

df_live["session_date"] = df_live["day"]
df_combo["session_date"] = df_combo["day"]

print("================================================================================")
print("             30-SESSION EXACT PROD REPLAY ANALYSIS (BASELINE VS PROPOSED)")
print("================================================================================")

# 1. Overall Totals
def compute_summary(df, name):
    wins = df[df["pnl"] > 0]
    losses = df[df["pnl"] < 0]
    be = df[df["pnl"] == 0]
    gp = wins["pnl"].sum()
    gl = losses["pnl"].sum()
    net = df["pnl"].sum()
    pf = abs(gp / gl) if gl != 0 else float("inf")
    wr = (len(wins) / len(df) * 100) if len(df) > 0 else 0
    avg_w = wins["pnl"].mean() if len(wins) > 0 else 0
    avg_l = losses["pnl"].mean() if len(losses) > 0 else 0
    payoff = abs(avg_w / avg_l) if avg_l != 0 else 0
    exp = (wr/100 * avg_w) - ((1 - wr/100) * abs(avg_l))
    return {
        "Config": name,
        "Trades": len(df),
        "Wins": len(wins),
        "Losses": len(losses),
        "BE": len(be),
        "WinRate%": f"{wr:.1f}%",
        "GrossWin": f"${gp:,.2f}",
        "GrossLoss": f"${gl:,.2f}",
        "NetPnL": f"${net:,.2f}",
        "AvgWin": f"${avg_w:.2f}",
        "AvgLoss": f"${avg_l:.2f}",
        "PayoffRatio": f"{payoff:.2f}",
        "ProfitFactor": f"{pf:.2f}",
        "Expectancy": f"${exp:.2f}"
    }

s_live = compute_summary(df_live, "BASELINE (Live Prod Settings: 1R Bank + 1m ATR Stops)")
s_combo = compute_summary(df_combo, "PROPOSED (Runner Retention + 25% Range Floor + Anti-Chase)")

print("\n--- 1. OVERALL 30-SESSION PERFORMANCE HEAD-TO-HEAD ---")
print(pd.DataFrame([s_live, s_combo]).to_string(index=False))

# 2. Session-by-Session Breakdown
live_by_day = df_live.groupby("session_date")["pnl"].agg(live_trades="count", live_net="sum").reset_index()
combo_by_day = df_combo.groupby("session_date")["pnl"].agg(combo_trades="count", combo_net="sum").reset_index()

merged = pd.merge(live_by_day, combo_by_day, on="session_date", how="outer").fillna(0).sort_values("session_date")
merged["delta_net"] = merged["combo_net"] - merged["live_net"]

print("\n--- 2. SESSION-BY-SESSION 30-DAY SCOREBOARD ---")
session_table = []
for idx, r in merged.iterrows():
    session_table.append({
        "Date": r["session_date"],
        "Base Trades": int(r["live_trades"]),
        "Base PnL": f"${r['live_net']:>9.2f}",
        "Prop Trades": int(r["combo_trades"]),
        "Prop PnL": f"${r['combo_net']:>9.2f}",
        "Improvement": f"${r['delta_net']:>+9.2f}"
    })
print(pd.DataFrame(session_table).to_string(index=False))

# 3. Strategy Performance Comparison
strat_live = df_live.groupby("strategy")["pnl"].agg(base_trades="count", base_pnl="sum").reset_index()
strat_combo = df_combo.groupby("strategy")["pnl"].agg(prop_trades="count", prop_pnl="sum").reset_index()
strat_merged = pd.merge(strat_live, strat_combo, on="strategy", how="outer").fillna(0)
strat_merged["strat_diff"] = strat_merged["prop_pnl"] - strat_merged["base_pnl"]

print("\n--- 3. STRATEGY-BY-STRATEGY BREAKDOWN ---")
strat_table = []
for idx, r in strat_merged.iterrows():
    strat_table.append({
        "Strategy": r["strategy"],
        "Base Trades": int(r["base_trades"]),
        "Base PnL": f"${r['base_pnl']:>9.2f}",
        "Prop Trades": int(r["prop_trades"]),
        "Prop PnL": f"${r['prop_pnl']:>9.2f}",
        "Improvement": f"${r['strat_diff']:>+9.2f}"
    })
print(pd.DataFrame(strat_table).to_string(index=False))

# 4. Long-Running Trades & R-Multiple Longevity Distribution
print("\n--- 4. RUNNER LONGEVITY & R-MULTIPLE DISTRIBUTION ---")
for name, df in [("BASELINE", df_live), ("PROPOSED", df_combo)]:
    r_vals = df["r"].dropna()
    r_1 = (r_vals >= 1.0).sum()
    r_2 = (r_vals >= 2.0).sum()
    r_3 = (r_vals >= 3.0).sum()
    r_5 = (r_vals >= 5.0).sum()
    max_r = r_vals.max() if len(r_vals) > 0 else 0
    max_pnl = df["pnl"].max()
    print(f"\n{name}:")
    print(f"  Trades reaching >= +1.0R: {r_1} ({r_1/len(df)*100:.1f}%)")
    print(f"  Trades reaching >= +2.0R: {r_2} ({r_2/len(df)*100:.1f}%)")
    print(f"  Trades reaching >= +3.0R: {r_3} ({r_3/len(df)*100:.1f}%)")
    print(f"  Trades reaching >= +5.0R: {r_5} ({r_5/len(df)*100:.1f}%)")
    print(f"  Maximum Single Trade R-Multiple: {max_r:.2f}R")
    print(f"  Maximum Single Trade PnL: ${max_pnl:,.2f}")

