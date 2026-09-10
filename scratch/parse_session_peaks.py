import re
import sqlite3
import json
import pandas as pd

# Load log lines
with open('scratch/20260908_full_log.txt', 'r', encoding='utf-8', errors='ignore') as f:
    log_text = f.read()

# Find all peak R / profit floor / trailing / stop replacement lines
peak_patterns = re.findall(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) .*?\[engine\] (\w+): profit floor set \(([\d\.]+), peak ([\d\.]+)R\)', log_text)
print("Peak patterns matched:", len(peak_patterns))
peak_dict = {}
for ts, sym, floor, peak_r in peak_patterns:
    peak_r = float(peak_r)
    if sym not in peak_dict or peak_r > peak_dict[sym]['peak_r']:
        peak_dict[sym] = {'ts': ts, 'floor': float(floor), 'peak_r': peak_r}

# Also check for trailing stop / scale out / stop updates
scale_outs = re.findall(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) .*?\[engine\] (\w+): strategy scale out -- (.*)', log_text)
print("Scale outs matched:", len(scale_outs))

ratchet_patterns = re.findall(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) .*?\[engine\] (\w+): .*?ratchet.*?([\d\.]+)', log_text, re.IGNORECASE)
print("Ratchets matched:", len(ratchet_patterns))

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
df_trades['entry_at'] = pd.to_datetime(df_trades['entry_at'])
df_trades['exit_at'] = pd.to_datetime(df_trades['exit_at'])
df_trades = df_trades.sort_values('entry_at')

print("\n--- Summary of Trades with Peak R Recorded ---")
for idx, row in df_trades.iterrows():
    sym = row['symbol']
    peak_info = peak_dict.get(sym, {'peak_r': None, 'floor': None})
    print(f"Trade #{idx+1:02d} | {sym:5s} | Side: {row['side']:4s} | Strat: {row['strategy']:18s} | Qty: {row['qty']:5.0f} | Entry: {row['entry_price']:7.2f} | Exit: {row['exit_price']:7.2f} | PnL: ${row['pnl']:8.2f} | R: {row['r_multiple']:5.2f}R | Peak R: {peak_info['peak_r']} | Reason: {row['exit_reason']}")

