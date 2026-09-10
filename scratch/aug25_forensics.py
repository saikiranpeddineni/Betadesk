import sqlite3
import json
from datetime import datetime, timezone

con = sqlite3.connect('data/alphadesk.db')
con.row_factory = sqlite3.Row
cur = con.cursor()
cur.execute("SELECT exit_at, symbol, pnl, payload FROM trades WHERE exit_at LIKE '2026-08-25%' ORDER BY exit_at")
trades = [dict(r) for r in cur.fetchall()]

bc = sqlite3.connect('data/bars_cache.db')
bc.row_factory = sqlite3.Row

def norm_ts(v):
    # some rows seconds, some ms
    return v / 1000.0 if v > 1e11 else float(v)

def get_bars(sym):
    start = int(datetime(2026, 8, 25, tzinfo=timezone.utc).timestamp())
    end = start + 86400
    rows = bc.execute(
        "SELECT ts, open, high, low, close, volume FROM bars WHERE symbol=? AND tf='1Min' "
        "AND ((ts>=? AND ts<?) OR (ts>=? AND ts<?)) ORDER BY ts",
        (sym, start, end, start*1000, end*1000)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['ts'] = norm_ts(d['ts'])
        out.append(d)
    return out

def vwap_at(bars, i):
    pv = vol = 0.0
    for b in bars[:i+1]:
        tp = (b['high'] + b['low'] + b['close']) / 3
        v = max(b['volume'], 0)
        pv += tp * v
        vol += v
    return pv / vol if vol else None

def atr14(bars, i):
    trs = []
    for j in range(max(1, i-13), i+1):
        h, l, pc = bars[j]['high'], bars[j]['low'], bars[j-1]['close']
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs) if trs else None

print(f"{'sym':5s} {'strat':13s} {'entryET':7s} {'entry':>8s} {'vwapD%':>7s} {'offHi%':>7s} {'stop%':>6s} {'ATR%':>5s} {'MFE_R':>6s} {'MAE_R':>6s} {'pnl':>8s}")
for t in trades:
    p = json.loads(t['payload'])
    sym = p['symbol']
    bars = get_bars(sym)
    if not bars:
        print(f"{sym:5s} -- no bars")
        continue
    ea = datetime.fromisoformat(p['entry_at'].replace('Z', '+00:00'))
    xa = datetime.fromisoformat(p['exit_at'].replace('Z', '+00:00'))
    entry_px = p['entry_price']
    ei = next((i for i, b in enumerate(bars) if b['ts'] >= ea.timestamp()), None)
    xi = next((i for i, b in enumerate(bars) if b['ts'] >= xa.timestamp()), len(bars)-1)
    if ei is None:
        print(f"{sym:5s} -- entry bar not found (entry {ea})")
        continue
    day_hi = max(b['high'] for b in bars[:ei+1])
    vw = vwap_at(bars, ei)
    a = atr14(bars, ei)
    ext_vw = (entry_px / vw - 1) * 100 if vw else float('nan')
    off_hi = (entry_px / day_hi - 1) * 100
    qty = p['qty']
    rm = p.get('r_multiple') or 0
    pnl_ps = p['pnl'] / qty if qty else 0
    risk_ps = abs(pnl_ps / rm) if rm else (a or abs(entry_px - p['exit_price']))
    mfe = mae = 0.0
    for b in bars[ei:xi+1]:
        if risk_ps:
            mfe = max(mfe, (b['high'] - entry_px) / risk_ps)
            mae = min(mae, (b['low'] - entry_px) / risk_ps)
    print(f"{sym:5s} {p['strategy']:13s} {ea.strftime('%H:%M')} {entry_px:8.2f} {ext_vw:6.1f}% {off_hi:6.1f}% {(abs(entry_px-p['exit_price'])/entry_px)*100:5.2f}% {(a/entry_px*100 if a else 0):5.2f}% {mfe:6.2f} {mae:6.2f} {p['pnl']:8.2f}")

# OR levels per losing symbol: first 15-min range vs breakout entry
print("\n=== OPENING RANGE (09:30-09:45 ET) vs ENTRY ===")
for t in trades:
    p = json.loads(t['payload'])
    sym = p['symbol']
    bars = get_bars(sym)
    if not bars:
        continue
    orb = [b for b in bars if 13*3600 <= b['ts'] < 13*3600+900]
    if not orb:
        continue
    orh = max(b['high'] for b in orb)
    orl = min(b['low'] for b in orb)
    ea = datetime.fromisoformat(p['entry_at'].replace('Z', '+00:00'))
    p_ = json.loads(t['payload'])
    print(f"{sym:5s} strat={p_['strategy']:13s} ORH={orh:8.2f} ORL={orl:8.2f} entry={p_['entry_price']:8.2f} at {ea.strftime('%H:%M')} ({'+' if p_['entry_price']>orh else ''}{(p_['entry_price']/orh-1)*100:.1f}% vs ORH)")
