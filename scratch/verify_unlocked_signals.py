import sys
sys.path.insert(0, 'backend')
import sqlite3
import pandas as pd
from app.indicators.ta import enrich
from app.strategies.trend_pullback import TrendPullback
from app.strategies.momentum import MomentumCross
from app.strategies.rsi_reversion import Rsi2Reversion
from app.strategies.reversal import VwapReversion
from app.strategies.relative_strength import RelativeStrength
from app.strategies.events import detect_event_and_facts
from app.strategies.base import StrategyContext
from app.core.domain import Regime

con = sqlite3.connect('data/bars_cache.db')
raw_df = pd.read_sql_query("SELECT ts, open, high, low, close, volume FROM bars WHERE symbol = 'TSLA' AND tf = '1Min' ORDER BY ts ASC LIMIT 1000", con)
unit = 'ms' if raw_df['ts'].iloc[0] > 1e11 else 's'
raw_df['timestamp'] = pd.to_datetime(raw_df['ts'], unit=unit, utc=True)
raw_df.set_index('timestamp', inplace=True)
df = enrich(raw_df)

tp = TrendPullback()
mom = MomentumCross()
rsi2 = Rsi2Reversion()
vwap = VwapReversion()
rs = RelativeStrength()

tp_signals = []
mom_signals = []
rsi2_signals = []
vwap_signals = []
rs_signals = []

for i in range(70, len(df)):
    sub = df.iloc[:i+1]
    event_type, facts = detect_event_and_facts('TSLA', sub, rs_score=0.85)
    ctx = StrategyContext(
        position=None,
        equity=100000.0,
        regime=Regime.TREND_UP,
        now=sub.index[-1],
        event_type=event_type,
        facts=facts,
        rs_score=0.85,
    )
    sig_tp = tp.on_bar(ctx, 'TSLA', sub)
    if sig_tp:
        tp_signals.append(sig_tp)
    sig_mom = mom.on_bar(ctx, 'TSLA', sub)
    if sig_mom:
        mom_signals.append(sig_mom)
    sig_rsi2 = rsi2.on_bar(ctx, 'TSLA', sub)
    if sig_rsi2:
        rsi2_signals.append(sig_rsi2)
    sig_vwap = vwap.on_bar(ctx, 'TSLA', sub)
    if sig_vwap:
        vwap_signals.append(sig_vwap)
    sig_rs = rs.on_bar(ctx, 'TSLA', sub)
    if sig_rs:
        rs_signals.append(sig_rs)



print(f"TSLA TrendPullback signals generated: {len(tp_signals)}")
for s in tp_signals[:3]:
    print("  TP:", s.reason, f"px={s.price}, sl={s.stop_loss}")

print(f"TSLA Momentum signals generated: {len(mom_signals)}")
for s in mom_signals[:3]:
    print("  MOM:", s.reason, f"px={s.price}, sl={s.stop_loss}")

print(f"TSLA Rsi2Reversion signals generated: {len(rsi2_signals)}")
for s in rsi2_signals[:3]:
    print("  RSI2:", s.reason, f"px={s.price}, sl={s.stop_loss}")

print(f"TSLA VwapReversion signals generated: {len(vwap_signals)}")
for s in vwap_signals[:3]:
    print("  VWAP:", s.reason, f"px={s.price}, sl={s.stop_loss}")

print(f"TSLA RelativeStrength signals generated: {len(rs_signals)}")
for s in rs_signals[:3]:
    print("  RS:", s.reason, f"px={s.price}, sl={s.stop_loss}")


