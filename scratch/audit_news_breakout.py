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
    records.append({
        'symbol': t.get('symbol'),
        'side': t.get('side'),
        'date': str(dt.date()) if dt else '',
        'time_et': dt.strftime('%H:%M') if dt else '',
        'entry_price': t.get('entry_price'),
        'exit_price': t.get('exit_price'),
        'pnl': float(t.get('pnl', 0.0)),
        'r_multiple': t.get('r_multiple'),
        'exit_reason': t.get('exit_reason')
    })

df = pd.DataFrame(records)
print(f"Total news_breakout trades: {len(df)}")
print(df.to_string())
