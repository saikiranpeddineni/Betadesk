import re
import sqlite3
import json
import pandas as pd
from datetime import datetime

# Load full log
with open('scratch/20260908_full_log.txt', 'r', encoding='utf-8', errors='ignore') as f:
    log_lines = f.readlines()

# Parse all log lines with timestamp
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
df_trades['entry_at_dt'] = pd.to_datetime(df_trades['entry_at']).dt.tz_localize(None)
df_trades['exit_at_dt'] = pd.to_datetime(df_trades['exit_at']).dt.tz_localize(None)
df_trades = df_trades.sort_values('entry_at')

# Also load entry orders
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
    df_orders['submitted_at_dt'] = pd.to_datetime(df_orders['submitted_at']).dt.tz_localize(None)

print(f"Total trades: {len(df_trades)}")

# Inspect for each trade: peak R during its lifetime
trade_details = []
for idx, t in df_trades.iterrows():
    sym = t['symbol']
    t_entry = t['entry_at_dt']
    t_exit = t['exit_at_dt']
    
    # Find log lines for this symbol between entry and exit (with a 2-minute buffer)
    sym_logs = [l for l in parsed_logs if sym in l['msg'] and (t_entry - pd.Timedelta(minutes=1)) <= l['ts'] <= (t_exit + pd.Timedelta(minutes=1))]
    
    # Check for peak R messages
    peaks = []
    for l in sym_logs:
        # e.g. [engine] EOSE: profit floor set (4.33, peak 1.0R)
        m_peak = re.search(r'peak\s+([\d\.]+)R', l['msg'], re.IGNORECASE)
        if m_peak:
            peaks.append(float(m_peak.group(1)))
        m_r = re.search(r'r_multiple[=:\s]+([\-\d\.]+)', l['msg'], re.IGNORECASE)
        if m_r:
            peaks.append(float(m_r.group(1)))
            
    max_peak_r = max(peaks) if peaks else None
    
    # Find matching entry order
    matching_orders = df_orders[(df_orders['symbol'] == sym) & (df_orders['leg'] == 'entry')]
    # find closest entry order prior to t_entry
    sl_price = None
    tp_price = None
    target_risk = None
    if len(matching_orders) > 0:
        # Sort by distance to entry_at
        diffs = (matching_orders['submitted_at_dt'] - t_entry).abs()
        best_order = matching_orders.iloc[diffs.argmin()]
        sl_price = best_order.get('stop_loss')
        tp_price = best_order.get('take_profit')
        if sl_price and t['entry_price']:
            unit_risk = abs(float(t['entry_price']) - float(sl_price))
            dollar_risk = unit_risk * float(t['qty'])
        else:
            dollar_risk = None
    else:
        dollar_risk = None

    trade_details.append({
        'trade_id': t['id'],
        'symbol': sym,
        'side': t['side'],
        'strategy': t['strategy'],
        'entry_at': str(t['entry_at']),
        'exit_at': str(t['exit_at']),
        'qty': t['qty'],
        'entry_price': t['entry_price'],
        'exit_price': t['exit_price'],
        'actual_pnl': t['pnl'],
        'actual_r': t['r_multiple'],
        'exit_reason': t['exit_reason'],
        'stop_loss': sl_price,
        'take_profit': tp_price,
        'dollar_risk': dollar_risk,
        'max_peak_r': max_peak_r
    })

df_details = pd.DataFrame(trade_details)
print(df_details[['symbol', 'strategy', 'entry_price', 'actual_pnl', 'actual_r', 'max_peak_r', 'exit_reason']].to_string())
df_details.to_csv('scratch/todays_trades_detailed.csv', index=False)
