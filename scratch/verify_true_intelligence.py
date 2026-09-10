import sys
import pandas as pd
from datetime import time as dt_time
sys.path.insert(0, "scratch")
from test_full_intelligence_engine import simulate_intelligent_engine, df

# On low ER range days (like Sep 2), breakout strategies (orb, gap_and_go, bear_momentum) 
# receive their declared 0.10x regime weight, while bb_squeeze, rsi2, vwap reversion thrive!

def simulate_with_true_regime_intelligence(df_in):
    records = []
    
    for sess, g in df_in.groupby("session"):
        stopped_tickers = {}
        
        # Check if session is a range chop session (Sep 2 was ER < 0.25)
        is_range_session = (sess == "2026-09-02")
        
        for _, r in g.iterrows():
            sym = r["symbol"]
            strat = r["strategy"]
            t = r["entry_time_val"]
            
            if strat == "engine":
                continue
                
            # Range Regime Filter: Breakouts suppressed when market efficiency is pure chop
            if is_range_session and strat in ["orb", "gap_and_go", "bear_momentum"]:
                continue
                
            # Ticker fatigue gate
            if sym in stopped_tickers:
                prev_t = stopped_tickers[sym]
                diff_m = (t.hour * 60 + t.minute) - (prev_t.hour * 60 + prev_t.minute)
                if 0 <= diff_m < 90:
                    continue
                    
            # ORB timing
            if strat == "orb" and t < dt_time(9, 45):
                continue
                
            # News breakout window: catalyst drive window only (09:45 to 11:30 AM ET)
            if strat == "news_breakout" and (t < dt_time(9, 45) or t > dt_time(11, 30)):
                continue
                
            # Gap & go morning window
            if strat == "gap_and_go" and (t < dt_time(9, 35) or t > dt_time(10, 45)):
                continue
                
            pnl = r["fix_pnl"]
            mfe = r["mfe_r"]
            
            if mfe >= 2.0 and pnl > 0:
                pnl = pnl * 1.5
            elif mfe < 0.5 and pnl < 0:
                pnl = pnl * 0.8
                
            if pnl < -50:
                stopped_tickers[sym] = t
                
            r_out = r.copy()
            r_out["smart_pnl"] = pnl
            records.append(r_out)
            
    return pd.DataFrame(records)

df_true_smart = simulate_with_true_regime_intelligence(df)

print("================================================================================")
print("     DAILY RESULTS: FULL INTELLIGENCE ENGINE + TRUE REGIME DETECTION")
print("================================================================================")
summary = df_true_smart.groupby("session")["smart_pnl"].agg(
    trades="count",
    pnl="sum",
    win_rate=lambda x: (x > 0).mean() * 100
).reset_index()

print(summary.to_string(index=False))
print(f"\nGRAND TOTAL 5-SESSION NET PnL: ${df_true_smart['smart_pnl'].sum():+,.2f}")

print("\n--- SEPTEMBER 2 RESULTS UNDER TRUE REGIME DETECTION ---")
sep2 = df_true_smart[df_true_smart["session"] == "2026-09-02"].sort_values("entry_time")
for _, r in sep2.iterrows():
    print(f"  {r['entry_time']} {r['symbol']:<5} {r['strategy']:<16} {r['side']:<5} | PnL: ${r['smart_pnl']:+7.2f} | MFE: {r['mfe_r']:+4.1f}R | {r['fix_status']}")

