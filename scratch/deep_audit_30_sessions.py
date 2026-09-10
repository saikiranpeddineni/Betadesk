import pandas as pd
import numpy as np

df_live = pd.read_csv("scratch/sweep__LIVE_now_trades.csv")
df_combo = pd.read_csv("scratch/sweep__COMBO2_trades.csv")

# Filter to the exact 30-session window: 2026-07-21 to 2026-08-31
start_day = "2026-07-21"
end_day = "2026-08-31"

df_live_30 = df_live[(df_live["day"] >= start_day) & (df_live["day"] <= end_day)]
df_combo_30 = df_combo[(df_combo["day"] >= start_day) & (df_combo["day"] <= end_day)]

print("=" * 100)
print("       EXACT 30-SESSION TICKER-BY-TICKER & STRATEGY PRODUCTION AUDIT")
print(f"       Date Range: {start_day} to {end_day} (30 Trading Sessions)")
print("=" * 100)

# 1. Overall Head-to-Head
def calc_summary(df, name):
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
        "Configuration": name,
        "Trades": len(df),
        "Wins": len(wins),
        "Losses": len(losses),
        "Win Rate": f"{wr:.1f}%",
        "Gross Profit": f"${gp:,.2f}",
        "Gross Loss": f"${gl:,.2f}",
        "Net Realized PnL": f"${net:>+10,.2f}",
        "Avg Win": f"${avg_w:.2f}",
        "Avg Loss": f"${avg_l:.2f}",
        "Payoff Ratio": f"{payoff:.2f}",
        "Profit Factor": f"{pf:.2f}",
        "Expectancy / Trade": f"${exp:.2f}"
    }

print("\n--- 1. OVERALL 30-SESSION PORTFOLIO SCOREBOARD ---")
s_live = calc_summary(df_live_30, "BASELINE (Live 1R Bank + 1m ATR Stops)")
s_combo = calc_summary(df_combo_30, "PROPOSED (Ratchet + 25% Range Floor + Anti-Chase)")
print(pd.DataFrame([s_live, s_combo]).to_string(index=False))

# 2. Ticker by Ticker Performance
t_live = df_live_30.groupby("symbol")["pnl"].agg(base_trades="count", base_pnl="sum").reset_index()
t_combo = df_combo_30.groupby("symbol")["pnl"].agg(prop_trades="count", prop_pnl="sum", wins=lambda x: (x > 0).sum()).reset_index()
t_merged = pd.merge(t_live, t_combo, on="symbol", how="outer").fillna(0).sort_values("prop_pnl", ascending=False)
t_merged["diff"] = t_merged["prop_pnl"] - t_merged["base_pnl"]
t_merged["win_rate"] = (t_merged["wins"] / t_merged["prop_trades"] * 100).fillna(0).round(1).astype(str) + "%"

print("\n--- 2. TOP PERFORMING TICKERS ACROSS LAST 30 SESSIONS ---")
ticker_rows = []
for idx, r in t_merged.iterrows():
    ticker_rows.append({
        "Ticker": r["symbol"],
        "Base Trades": int(r["base_trades"]),
        "Base PnL": f"${r['base_pnl']:>8.2f}",
        "Prop Trades": int(r["prop_trades"]),
        "Prop Win%": r["win_rate"],
        "Prop PnL": f"${r['prop_pnl']:>8.2f}",
        "Improvement": f"${r['diff']:>+8.2f}"
    })
print(pd.DataFrame(ticker_rows).to_string(index=False))

# 3. Strategy by Strategy Performance
s_live_st = df_live_30.groupby("strategy")["pnl"].agg(base_trades="count", base_pnl="sum").reset_index()
s_combo_st = df_combo_30.groupby("strategy")["pnl"].agg(prop_trades="count", prop_pnl="sum", wins=lambda x: (x > 0).sum()).reset_index()
s_merged = pd.merge(s_live_st, s_combo_st, on="strategy", how="outer").fillna(0).sort_values("prop_pnl", ascending=False)
s_merged["diff"] = s_merged["prop_pnl"] - s_merged["base_pnl"]
s_merged["win_rate"] = (s_merged["wins"] / s_merged["prop_trades"] * 100).fillna(0).round(1).astype(str) + "%"

print("\n--- 3. STRATEGY BREAKDOWN ACROSS LAST 30 SESSIONS ---")
strat_rows = []
for idx, r in s_merged.iterrows():
    strat_rows.append({
        "Strategy": r["strategy"],
        "Base Trades": int(r["base_trades"]),
        "Base PnL": f"${r['base_pnl']:>8.2f}",
        "Prop Trades": int(r["prop_trades"]),
        "Prop Win%": r["win_rate"],
        "Prop PnL": f"${r['prop_pnl']:>8.2f}",
        "Improvement": f"${r['diff']:>+8.2f}"
    })
print(pd.DataFrame(strat_rows).to_string(index=False))

# 4. R-Multiple Distribution
print("\n--- 4. RUNNER LONGEVITY & R-MULTIPLE AUDIT (LAST 30 SESSIONS) ---")
for name, df in [("BASELINE", df_live_30), ("PROPOSED", df_combo_30)]:
    r_vals = df["r"].dropna()
    r_1 = (r_vals >= 1.0).sum()
    r_2 = (r_vals >= 2.0).sum()
    r_3 = (r_vals >= 3.0).sum()
    r_5 = (r_vals >= 5.0).sum()
    max_r = r_vals.max() if len(r_vals) > 0 else 0
    max_pnl = df["pnl"].max()
    print(f"\n{name}:")
    print(f"  Total Trades: {len(df)}")
    print(f"  Trades >= +1.0R: {r_1} ({r_1/len(df)*100:.1f}%)")
    print(f"  Trades >= +2.0R: {r_2} ({r_2/len(df)*100:.1f}%)")
    print(f"  Trades >= +3.0R: {r_3} ({r_3/len(df)*100:.1f}%)")
    print(f"  Trades >= +5.0R: {r_5} ({r_5/len(df)*100:.1f}%)")
    print(f"  Max Single Trade R: {max_r:.2f}R")
    print(f"  Max Single Trade PnL: ${max_pnl:,.2f}")
