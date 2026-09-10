import re
import sqlite3
import json
import pandas as pd
from datetime import datetime, timedelta

# Load full log
with open('scratch/20260908_full_log.txt', 'r', encoding='utf-8', errors='ignore') as f:
    log_lines = f.readlines()

parsed_logs = []
for line in log_lines:
    m = re.match(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+(\w+)\s+alphadesk:\s+(.*)', line)
    if m:
        ts_str, level, msg = m.groups()
        try:
            ts = datetime.strptime(ts_str, '%Y-%m-%d %H:%M:%S,%f')
            parsed_logs.append({'ts': ts, 'level': level, 'msg': msg, 'raw': line.strip()})
        except Exception:
            pass

print(f"Parsed {len(parsed_logs)} log events.")

# Load trades from DB
conn = sqlite3.connect('data/alphadesk.db')
cur = conn.cursor()
trades_rows = cur.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at LIKE '2026-09-08%'").fetchall()

trades = []
for r in trades_rows:
    p = json.loads(r[5]) if r[5] else {}
    trades.append({
        'id': r[0],
        'exit_at': r[1],
        'symbol': r[2],
        'pnl': float(r[3]),
        'mode': r[4],
        **p
    })

df_trades = pd.DataFrame(trades)
# Convert UTC to naive then add 5 hours 30 mins to match log timestamps (IST)
df_trades['entry_at_utc'] = pd.to_datetime(df_trades['entry_at']).dt.tz_localize(None)
df_trades['exit_at_utc'] = pd.to_datetime(df_trades['exit_at']).dt.tz_localize(None)
df_trades['entry_at_log'] = df_trades['entry_at_utc'] + timedelta(hours=5, minutes=30)
df_trades['exit_at_log'] = df_trades['exit_at_utc'] + timedelta(hours=5, minutes=30)
df_trades = df_trades.sort_values('entry_at_utc').reset_index(drop=True)

# Load orders
orders_rows = cur.execute("SELECT id, ts, mode, payload FROM orders WHERE ts LIKE '2026-09-08%'").fetchall()
orders = []
for r in orders_rows:
    p = json.loads(r[3]) if r[3] else {}
    orders.append({
        'order_id': r[0],
        'ts': r[1],
        **p
    })
df_orders = pd.DataFrame(orders)
if 'submitted_at' in df_orders.columns:
    df_orders['submitted_at_utc'] = pd.to_datetime(df_orders['submitted_at']).dt.tz_localize(None)
    df_orders['submitted_at_log'] = df_orders['submitted_at_utc'] + timedelta(hours=5, minutes=30)

print(f"Total trades: {len(df_trades)}")

# Match each trade to its logs and find peak R / peak prices
results = []
for idx, t in df_trades.iterrows():
    sym = t['symbol']
    t_entry_log = t['entry_at_log']
    t_exit_log = t['exit_at_log']
    
    # Find logs for this symbol within [entry - 10s, exit + 10s]
    sym_logs = [
        l for l in parsed_logs 
        if sym in l['msg'] and (t_entry_log - timedelta(seconds=10)) <= l['ts'] <= (t_exit_log + timedelta(seconds=10))
    ]
    
    # Check for peak R, profit floors, price quotes
    peaks = []
    prices = []
    for l in sym_logs:
        # e.g. [engine] EOSE: profit floor set (4.33, peak 1.0R)
        m_floor = re.search(r'profit floor set.*?peak\s+([\d\.]+)R', l['msg'], re.IGNORECASE)
        if m_floor:
            peaks.append(float(m_floor.group(1)))
        m_r = re.search(r'r_multiple[=:\s]+([\-\d\.]+)', l['msg'], re.IGNORECASE)
        if m_r:
            peaks.append(float(m_r.group(1)))
        m_price = re.search(r'price\s+([\d\.]+)', l['msg'], re.IGNORECASE)
        if m_price:
            prices.append(float(m_price.group(1)))
            
    # Also find matching entry order
    matching_orders = df_orders[(df_orders['symbol'] == sym) & (df_orders['leg'] == 'entry')]
    sl_price = None
    tp_price = None
    if len(matching_orders) > 0:
        diffs = (matching_orders['submitted_at_log'] - t_entry_log).abs()
        best_order = matching_orders.iloc[diffs.argmin()]
        sl_price = best_order.get('stop_loss')
        tp_price = best_order.get('take_profit')
        
    actual_r = float(t['r_multiple'])
    max_peak_r = max(peaks) if peaks else (actual_r if actual_r > 0 else None)
    
    results.append({
        'idx': idx + 1,
        'id': t['id'][:8],
        'symbol': sym,
        'strategy': t['strategy'],
        'side': t['side'],
        'entry_at_utc': t['entry_at_utc'].strftime('%H:%M:%S'),
        'exit_at_utc': t['exit_at_utc'].strftime('%H:%M:%S'),
        'qty': t['qty'],
        'entry_price': t['entry_price'],
        'exit_price': t['exit_price'],
        'actual_pnl': t['pnl'],
        'actual_r': actual_r,
        'max_peak_r': max_peak_r,
        'stop_loss': sl_price,
        'take_profit': tp_price,
        'exit_reason': t['exit_reason'],
        'log_count': len(sym_logs)
    })

df_res = pd.DataFrame(results)
print(df_res[['idx', 'symbol', 'strategy', 'entry_at_utc', 'exit_at_utc', 'actual_pnl', 'actual_r', 'max_peak_r', 'exit_reason']].to_string())
df_res.to_csv('scratch/matched_trades_analysis.csv', index=False)
