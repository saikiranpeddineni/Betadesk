import sys
sys.path.insert(0, 'backend')
import sqlite3
import pandas as pd
from app.indicators.ta import enrich

con = sqlite3.connect('data/bars_cache.db')
# Pick an active trending symbol, e.g., TSLA or NVDA or AAPL
for sym in ['TSLA', 'AAPL', 'AMD']:
    raw_df = pd.read_sql_query(
        "SELECT ts, open, high, low, close, volume FROM bars WHERE symbol = ? AND tf = '1Min' ORDER BY ts ASC LIMIT 1000",
        con, params=[sym]
    )
    if raw_df.empty:
        continue
    sample_ts = raw_df['ts'].iloc[0]
    unit = 'ms' if sample_ts > 1e11 else 's'
    raw_df['timestamp'] = pd.to_datetime(raw_df['ts'], unit=unit, utc=True)
    raw_df.set_index('timestamp', inplace=True)
    df = enrich(raw_df)
    
    print(f"\n================ Symbol: {sym} ({len(df)} 1-min bars) ================")
    
    # 1. Trend Pullback checks
    c_er = (df['er20'] >= 0.35).sum()
    c_uptrend = ((df['ema20'] > df['ema50']) & ((df['ema20'] - df['ema50'])/df['ema50'] >= 0.002) & (df['close'] > df['vwap'])).sum()
    c_vol = (df['vol_z'] <= 0.5).sum()
    c_dip = (c_uptrend & (df['low'] <= df['ema20']) & (df['low'] >= (df['ema50'] - 0.5*df['atr14']))).sum()
    c_rsi = (df['rsi14'].between(40, 55)).sum()
    
    # Rejection candle
    candle_range = (df['high'] - df['low']).clip(lower=1e-6)
    lower_wick = df[['open', 'close']].min(axis=1) - df['low']
    wick_ratio = lower_wick / candle_range
    c_wick = (wick_ratio >= 0.40).sum()
    c_green = (df['close'] > df['open']) & (df['close'] > df['ema20'])
    
    tp_all = (
        (df['er20'] >= 0.35) &
        (df['ema20'] > df['ema50']) & ((df['ema20'] - df['ema50'])/df['ema50'] >= 0.002) & (df['close'] > df['vwap']) &
        (df['vol_z'] <= 0.5) &
        (df['low'] <= df['ema20']) & (df['low'] >= (df['ema50'] - 0.5*df['atr14'])) &
        (df['rsi14'].between(40, 55)) &
        c_green & (wick_ratio >= 0.40)
    ).sum()
    
    print(f"Trend Pullback Long Checks:")
    print(f"  er20 >= 0.35: {c_er}/{len(df)}")
    print(f"  uptrend (ema20>ema50 & close>vwap): {c_uptrend}/{len(df)}")
    print(f"  vol_z <= 0.5: {c_vol}/{len(df)}")
    print(f"  low dipped to EMA20/50 zone: {c_dip}/{len(df)}")
    print(f"  rsi14 between 40-55: {c_rsi}/{len(df)}")
    print(f"  wick_ratio >= 0.40: {c_wick}/{len(df)}")
    print(f"  --> ALL 9 CONDITIONS SIMULTANEOUSLY: {tp_all}/{len(df)}")
    
    # 2. Momentum checks
    prev_ema9 = df['ema9'].shift(1)
    prev_ema20 = df['ema20'].shift(1)
    crossed_up = (prev_ema9 <= prev_ema20) & (df['ema9'] > df['ema20'])
    c_cross = crossed_up.sum()
    mom_entry = (
        crossed_up &
        (df['close'] > df['vwap']) &
        (df['macd_hist'] > df['macd_hist'].shift(1)) &
        df['rsi14'].between(50, 78) &
        (df['ema20'] > df['vwap'])
    ).sum()
    print(f"\nMomentum Cross Checks:")
    print(f"  Single-bar EMA9/20 Cross Up: {c_cross}/{len(df)}")
    print(f"  --> Valid Momentum Long Entries: {mom_entry}/{len(df)}")
    
    # In-trend continuation check (what if we allowed pullback to EMA9/20 in existing trend?)
    in_trend = (df['ema9'] > df['ema20']) & (df['close'] > df['vwap']) & (df['macd_hist'] > 0)
    trend_pullback_ema9 = in_trend & (df['low'] <= df['ema9']) & (df['close'] > df['open'])
    print(f"  --> Potential Trend Continuation Dips to EMA9: {trend_pullback_ema9.sum()}/{len(df)}")

    # 3. RSI2 Reversion Checks
    rsi2_low = (df['rsi2'] <= 5.0).sum()
    rsi2_connors = (df['rsi2'] <= 10.0).sum()
    rsi2_setup_current = (
        (df['rsi2'] <= 5.0) & (df['close'] > df['vwap']) & 
        (df['close'] > df['open']) & (df['low'] > df['low'].shift(1))
    ).sum()
    # Correct Connors RSI(2): dip bar was <= 10, current bar closes green
    rsi2_dip_reversal = (
        (df['rsi2'].shift(1) <= 10.0) & (df['close'] > df['vwap']) &
        (df['close'] > df['open']) & (df['low'] >= df['low'].shift(1))
    ).sum()
    print(f"\nRSI2 Reversion Checks:")
    print(f"  rsi2 <= 5.0: {rsi2_low}/{len(df)}")
    print(f"  rsi2 <= 10.0: {rsi2_connors}/{len(df)}")
    print(f"  --> Current Paradoxical Setup (rsi2<=5 AND green AND higher-low): {rsi2_setup_current}/{len(df)}")
    print(f"  --> Realistic Connors Dip-Reversal (prev_rsi2<=10 & green reversal): {rsi2_dip_reversal}/{len(df)}")

    # 4. VWAP Reversion Checks
    dist_vwap_pct = (df['close'] / df['vwap'] - 1.0) * 100.0
    atr_pct = df['atr14'] / df['close'] * 100.0
    is_ext = (dist_vwap_pct.abs() > 2.0).sum()
    # Reversal requires: is_extended AND is_rejected (wick body ratio < 0.3) AND dist_vwap > 2.0%
    body = (df['close'] - df['open']).abs()
    bar_range = (df['high'] - df['low']).clip(lower=1e-6)
    is_rejected = (body / bar_range < 0.3)
    c_reversal_event = ((dist_vwap_pct.abs() > 2.0) & is_rejected).sum()
    print(f"\nVWAP Reversion Checks:")
    print(f"  Bars with |dist_vwap| > 2.0%: {is_ext}/{len(df)}")
    print(f"  --> EventType.REVERSAL trigger (|dist|>2% & body/range<0.3): {c_reversal_event}/{len(df)}")

    # 5. Relative Strength Checks
    local_high = df['high'].shift(1).rolling(30).max()
    breakout_30 = (df['close'] > local_high).sum()
    # Current condition requires: rs_score > 0.8 AND dist_vwap < 0 AND close > 30-bar high!
    rs_paradox = ((dist_vwap_pct < 0) & (df['close'] > local_high)).sum()
    print(f"\nRelative Strength Checks:")
    print(f"  Bars breaking 30-bar high: {breakout_30}/{len(df)}")
    print(f"  --> Paradox (breaking 30-bar high WHILE BELOW VWAP): {rs_paradox}/{len(df)}")

