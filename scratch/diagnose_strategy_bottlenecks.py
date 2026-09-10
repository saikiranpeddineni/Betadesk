import sys
sys.path.insert(0, 'backend')
import sqlite3
import pandas as pd
import numpy as np
from zoneinfo import ZoneInfo

from app.indicators.ta import enrich
from app.strategies.trend_pullback import TrendPullback
from app.strategies.reversal import VwapReversion
from app.strategies.relative_strength import RelativeStrength
from app.strategies.momentum import MomentumCross
from app.strategies.rsi_reversion import Rsi2Reversion
from app.strategies.news_breakout import NewsBreakout
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.gap_and_go import GapAndGo
from app.strategies.bb_squeeze import BollingerBandSqueeze
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts
from app.ai.regime import detect_regime
from app.core.domain import Regime, SignalAction

ET = ZoneInfo("America/New_York")

# Find symbols with the most 1Min bars
con = sqlite3.connect('data/bars_cache.db')
top_symbols = [r[0] for r in con.cursor().execute("""
    SELECT symbol, count(*) as c 
    FROM bars 
    WHERE tf = '1Min' 
    GROUP BY symbol 
    ORDER BY c DESC 
    LIMIT 10
""").fetchall()]

print(f"Top 10 symbols with bars: {top_symbols}")

strategies = {
    "orb": OpeningRangeBreakout(),
    "gap_and_go": GapAndGo(),
    "bb_squeeze": BollingerBandSqueeze(),
    "trend_pullback": TrendPullback(),
    "vwap_reversion": VwapReversion(),
    "relative_strength": RelativeStrength(),
    "momentum": MomentumCross(),
    "rsi2_reversion": Rsi2Reversion(),
    "news_breakout": NewsBreakout(),
}

raw_signals = {k: 0 for k in strategies}
regime_counts = {r: 0 for r in Regime}

for sym in top_symbols:
    raw_df = pd.read_sql_query(
        "SELECT ts, open, high, low, close, volume FROM bars WHERE symbol = ? AND tf = '1Min' ORDER BY ts ASC",
        con, params=[sym]
    )
    if raw_df.empty or len(raw_df) < 100:
        continue
    
    # parse timestamp (handle seconds vs milliseconds)
    sample_ts = raw_df['ts'].iloc[0]
    unit = 'ms' if sample_ts > 1e11 else 's'
    raw_df['timestamp'] = pd.to_datetime(raw_df['ts'], unit=unit, utc=True)
    raw_df.set_index('timestamp', inplace=True)
    
    # enrich
    try:
        enriched_df = enrich(raw_df)
    except Exception as e:
        print(f"Enrich error on {sym}: {e}")
        continue
        
    for strat in strategies.values():
        strat.reset()
        
    # Walk forward bar by bar over a sample of 1000 bars
    sample_bars = min(len(enriched_df), 1500)
    for i in range(70, sample_bars):
        sub_df = enriched_df.iloc[:i+1]
        now_ts = sub_df.index[-1]
        
        regime, _ = detect_regime(sub_df)
        regime_counts[regime] += 1
        
        event_type, facts = detect_event_and_facts(sym, sub_df, rs_score=0.85)
        ctx = StrategyContext(
            position=None,
            equity=100000.0,
            regime=regime,
            now=now_ts,
            event_type=event_type,
            facts=facts,
            rs_score=0.85,
        )

        
        for name, strat in strategies.items():
            try:
                sig = strat.on_bar(ctx, sym, sub_df)
                if sig and sig.action in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
                    raw_signals[name] += 1
            except Exception as e:
                pass

print("\n--- Empirical Test Results Across Top 10 Symbols (~15,000 Bars) ---")
print("\nRegime Distribution:")
total_bars = sum(regime_counts.values())
for r, c in regime_counts.items():
    pct = (c / total_bars * 100) if total_bars else 0
    print(f"  {r.value:<15}: {c:>6} bars ({pct:.1f}%)")

print("\nRaw Signals Generated (Before Pipeline Filtering):")
for name, cnt in sorted(raw_signals.items(), key=lambda x: x[1], reverse=True):
    print(f"  {name:<20}: {cnt:>5} signals")
