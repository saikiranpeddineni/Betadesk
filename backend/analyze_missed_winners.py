import sqlite3
import pandas as pd
import json
import urllib.request
import re
from datetime import datetime, timezone

# 1. Fetch all closed trades today
conn = sqlite3.connect(r'c:\Users\peddi\Desktop\Bots\Betadesk\data\alphadesk.db')
trades_df = pd.read_sql("SELECT * FROM trades WHERE exit_at LIKE '2026-10-05%' ORDER BY exit_at ASC", conn)
trades = [json.loads(p) for p in trades_df['payload']]

def get_bars(symbol):
    try:
        url = f"http://127.0.0.1:8788/api/bars?symbol={symbol}&timeframe=1Min&limit=300"
        with urllib.request.urlopen(url) as resp:
            data = json.loads(resp.read().decode())
            return data.get('bars', [])
    except Exception as e:
        return []

print("=" * 90)
print("PART 1: MISSED R / RUNNER POTENTIAL ON TODAY'S CLOSED TRADES")
print("=" * 90)

for t in trades:
    sym = t['symbol']
    side = t['side']
    entry_px = float(t['entry_price'])
    exit_px = float(t['exit_price'])
    realized_pnl = float(t['pnl'])
    r_mult = float(t.get('r_multiple') or 0.0)
    qty = float(t['qty'])
    exit_at = t.get('exit_at')
    exit_reason = t.get('exit_reason', '')[:60]
    
    # Calculate initial risk per share
    if r_mult != 0:
        dir_mult = 1.0 if side == 'long' else -1.0
        risk_per_share = abs((exit_px - entry_px) / r_mult) if r_mult != 0 else (entry_px * 0.01)
    else:
        risk_per_share = entry_px * 0.01

    bars = get_bars(sym)
    if not bars:
        print(f"{sym} ({side}): No bars available | Realized PnL: ${realized_pnl:+.2f} ({r_mult:+.2f}R)")
        continue
    
    # Find max favorable excursion after exit
    latest_bar = bars[-1]
    curr_px = latest_bar['c']
    
    if side == 'long':
        max_px_after = max(b['h'] for b in bars)
        mfe_r = (max_px_after - entry_px) / risk_per_share if risk_per_share > 0 else 0.0
        missed_r = mfe_r - r_mult
        missed_pnl = (max_px_after - exit_px) * qty
    else:
        min_px_after = min(b['l'] for b in bars)
        mfe_r = (entry_px - min_px_after) / risk_per_share if risk_per_share > 0 else 0.0
        missed_r = mfe_r - r_mult
        missed_pnl = (exit_px - min_px_after) * qty
        
    print(f"\n{sym:5s} | {side.upper():5s} | Qty: {qty:5g} | Entry: ${entry_px:7.2f} | Exit: ${exit_px:7.2f} | Current: ${curr_px:7.2f}")
    print(f"  Realized: ${realized_pnl:+8.2f} ({r_mult:+.2f}R) | Exit Reason: {exit_reason}")
    if side == 'long':
        print(f"  Session Peak High: ${max_px_after:.2f} -> Max Potential: +{mfe_r:.2f}R")
    else:
        print(f"  Session Peak Low:  ${min_px_after:.2f} -> Max Potential: +{mfe_r:.2f}R")
    
    if missed_r > 0.3:
        print(f"  >>> MISSED RUNNER MOVE: +{missed_r:.2f}R left on table (~${missed_pnl:+,.2f})!")
    else:
        print(f"  [Good Exit] Little to no upside left after exit (diff: {missed_r:+.2f}R)")

print("\n" + "=" * 90)
print("PART 2: FORENSIC AUDIT OF TODAY'S REJECTIONS (TRAP DODGED VS. MISSED WINNER)")
print("=" * 90)

# Fetch logs from server
try:
    with urllib.request.urlopen("http://127.0.0.1:8788/api/logs?limit=300") as resp:
        logs = json.loads(resp.read().decode())
except Exception as e:
    logs = []

rejections = []
for l in logs:
    msg = l.get('message', '')
    if "GEMINI REJECTED" in msg or "risk rejected" in msg:
        rejections.append(l)

print(f"Total rejection events captured in logs: {len(rejections)}")

seen = set()
for r in rejections:
    msg = r['message']
    ts = r['ts'][:19]
    # Parse symbol and reason
    m = re.search(r'(?:GEMINI REJECTED|risk rejected)\s+([A-Z0-9]+)\s+([a-z0-9_]+)?:\s*(.*)', msg)
    if not m:
        m2 = re.search(r'([A-Z0-9]+):\s*risk rejected\s+([a-z0-9_]+)\s*--\s*(.*)', msg)
        if m2:
            sym, strat, reason = m2.group(1), m2.group(2), m2.group(3)
        else:
            continue
    else:
        sym, strat, reason = m.group(1), m.group(2) or "unknown", m.group(3)
        
    key = (sym, strat, ts[:16])
    if key in seen:
        continue
    seen.add(key)
    
    bars = get_bars(sym)
    if not bars:
        continue
    curr_px = bars[-1]['c']
    day_open = bars[0]['o']
    day_high = max(b['h'] for b in bars)
    day_low = min(b['l'] for b in bars)
    
    print(f"\n[{ts}] REJECTED: {sym} ({strat})")
    print(f"  Reason: {reason[:80]}")
    print(f"  Session Stats: Day Open: ${day_open:.2f} | Current: ${curr_px:.2f} | High: ${day_high:.2f} | Low: ${day_low:.2f}")
