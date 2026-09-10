import sqlite3
import json
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
ET = ZoneInfo('America/New_York')

con = sqlite3.connect('data/alphadesk.db')
rows = con.execute('SELECT payload FROM trades').fetchall()
con.close()

records = []
for (p_str,) in rows:
    if not p_str or 'news_breakout' not in p_str:
        continue
    t = json.loads(p_str)
    entry_at = t.get('entry_at')
    dt = datetime.fromisoformat(entry_at.replace('Z', '+00:00')).astimezone(ET) if entry_at else None
    price = float(t.get('entry_price', 0.0))
    pnl = float(t.get('pnl', 0.0))
    hour = dt.hour if dt else 0
    minute = dt.minute if dt else 0
    time_num = hour * 60 + minute
    
    # Check if meets new filters:
    # 1. min_price >= 3.0
    # 2. time between 09:45 and 10:45
    pass_price = price >= 3.0
    pass_time = (9 * 60 + 45) <= time_num <= (10 * 60 + 45)
    
    records.append({
        'symbol': t.get('symbol'),
        'date': str(dt.date()) if dt else '',
        'time_et': dt.strftime('%H:%M') if dt else '',
        'price': price,
        'base_pnl': pnl,
        'pass_price': pass_price,
        'pass_time': pass_time,
        'kept': pass_price and pass_time
    })

df = pd.DataFrame(records)
print('All news_breakout trades:')
print(df[['symbol', 'date', 'time_et', 'price', 'base_pnl', 'kept']].to_string())

base_total = df['base_pnl'].sum()
kept_df = df[df['kept']]
kept_total = kept_df['base_pnl'].sum()

print(f"\nOriginal news_breakout total: ${base_total:+,.2f} ({len(df)} trades, {(df['base_pnl'] > 0).mean()*100:.1f}% WR)")
print(f"With min_price >= $3.0 + 09:45-10:45 cutoff: ${kept_total:+,.2f} ({len(kept_df)} trades, {(kept_df['base_pnl'] > 0).mean()*100:.1f}% WR)")
