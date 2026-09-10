import sys
sys.path.insert(0, "scratch")
from test_full_intelligence_engine import simulate_intelligent_engine, df

df_smart = simulate_intelligent_engine(df)
sep2 = df_smart[df_smart["session"] == "2026-09-02"].sort_values("entry_time")

print("================================================================================")
print("             SEPTEMBER 2 UNDER INTELLIGENCE ENGINE")
print("================================================================================")
cum = 0
for _, r in sep2.iterrows():
    cum += r["smart_pnl"]
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['smart_pnl']:+7.2f} | Cum: ${cum:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")

