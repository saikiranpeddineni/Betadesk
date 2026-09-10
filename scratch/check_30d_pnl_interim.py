import pandas as pd

df_live = pd.read_csv("scratch/sweep__LIVE_now_trades.csv")
df_combo = pd.read_csv("scratch/sweep__COMBO2_trades.csv")

# Filter to the exact 30-session window: 2026-07-21 to 2026-08-31
start_day = "2026-07-21"
end_day = "2026-08-31"

df_live_30 = df_live[(df_live["day"] >= start_day) & (df_live["day"] <= end_day)]
df_combo_30 = df_combo[(df_combo["day"] >= start_day) & (df_combo["day"] <= end_day)]

def calc_metrics(df, label):
    wins = df[df["pnl"] > 0]
    losses = df[df["pnl"] < 0]
    net_pnl = df["pnl"].sum()
    gp = wins["pnl"].sum()
    gl = losses["pnl"].sum()
    wr = len(wins) / len(df) * 100 if len(df) > 0 else 0
    pf = abs(gp / gl) if gl != 0 else float("inf")
    return {
        "Config": label,
        "Trades": len(df),
        "Wins": len(wins),
        "Losses": len(losses),
        "Win Rate": f"{wr:.1f}%",
        "Gross Profit": f"${gp:,.2f}",
        "Gross Loss": f"${gl:,.2f}",
        "Net Realized PnL": f"${net_pnl:>+10,.2f}",
        "Profit Factor": f"{pf:.2f}"
    }

m_live = calc_metrics(df_live_30, "Baseline (1R Bank + 1m ATR Stops)")
m_combo = calc_metrics(df_combo_30, "Proposed (Ratchet + 25% Range Floor)")

print("=== EXACT 30-SESSION PERFORMANCE (2026-07-21 to 2026-08-31) ===")
print(pd.DataFrame([m_live, m_combo]).to_string(index=False))

# Day by day breakdown for the 30 sessions
daily_live = df_live_30.groupby("day")["pnl"].agg(live_pnl="sum", live_trades="count").reset_index()
daily_combo = df_combo_30.groupby("day")["pnl"].agg(prop_pnl="sum", prop_trades="count").reset_index()
merged = pd.merge(daily_live, daily_combo, on="day", how="outer").fillna(0).sort_values("day")
merged["diff"] = merged["prop_pnl"] - merged["live_pnl"]

print("\n=== DAY-BY-DAY 30 SESSIONS SCOREBOARD ===")
rows = []
for idx, r in merged.iterrows():
    rows.append({
        "Date": r["day"],
        "Baseline PnL": f"${r['live_pnl']:>8.2f} ({int(r['live_trades'])}t)",
        "Proposed PnL": f"${r['prop_pnl']:>8.2f} ({int(r['prop_trades'])}t)",
        "Net Difference": f"${r['diff']:>+8.2f}"
    })
print(pd.DataFrame(rows).to_string(index=False))
