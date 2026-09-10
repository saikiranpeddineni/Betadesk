import sqlite3
import json
from datetime import datetime

con = sqlite3.connect('data/alphadesk.db')
con.row_factory = sqlite3.Row
cur = con.cursor()

cur.execute("""
    SELECT id, exit_at, symbol, pnl, mode, payload FROM trades
    WHERE exit_at LIKE '2026-08-25%'
    ORDER BY exit_at
""")
rows = cur.fetchall()

print("=== REMAINING TRADES ===")
for r in rows[10:]:
    p = json.loads(r['payload'])
    ea = datetime.fromisoformat(p['entry_at'])
    xa = datetime.fromisoformat(p['exit_at'])
    hold = (xa - ea).total_seconds() / 60
    print(f"{p['symbol']:6s} {p['strategy']:14s} {p['side']:5s} {ea.strftime('%H:%M:%S')} {xa.strftime('%H:%M:%S')} {hold:8.1f} {p['qty']:7.0f} {p['entry_price']:8.2f} {p['exit_price']:8.4f} {p['pnl_pct']*100:6.2f}% R={p.get('r_multiple')} {p['pnl']:9.2f} {p['exit_reason']}")

print("\n=== EQUITY SNAPSHOTS AUG 25 ===")
cur.execute("SELECT ts, mode, equity, cash FROM equity_snapshots WHERE ts LIKE '2026-08-25%' ORDER BY ts")
snaps = cur.fetchall()
if snaps:
    prev = None
    for s in snaps:
        d = f" delta={s['equity']-prev:+.2f}" if prev is not None else ""
        print(f"{s['ts']} equity=${s['equity']:.2f}{d}")
        prev = s['equity']

print("\n=== LAST 12 SESSIONS ===")
cur.execute("""
    SELECT substr(exit_at,1,10) as day, COUNT(*) n, SUM(pnl) pnl,
           SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) wins
    FROM trades GROUP BY day ORDER BY day DESC LIMIT 12
""")
for r in cur.fetchall():
    print(f"{r['day']} n={r['n']:3d} wins={r['wins']} pnl=${r['pnl']:+10.2f}")

# SPY context from bars cache
print("\n=== MARKET CONTEXT (SPY if cached) ===")
for db in ('data/alphadesk.db', 'data/bars_cache.db'):
    try:
        c2 = sqlite3.connect(db)
        c2.row_factory = sqlite3.Row
        r2 = c2.execute("SELECT COUNT(*) FROM bars WHERE symbol IN ('SPY','QQQ')").fetchone()
        print(f"{db}: spy/qqq rows={r2[0]}")
        rows2 = c2.execute("""
            SELECT symbol, MIN(low) lo, MAX(high) hi, FIRST_VALUE(open) OVER (ORDER BY ts) o,
                   LAST_VALUE(close) OVER (ORDER BY ts ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) c
            FROM bars WHERE symbol='SPY' AND tf='1m' AND ts >= 1758494400000 AND ts < 1758580800000
            GROUP BY symbol LIMIT 1
        """).fetchall()
        for x in rows2:
            print(dict(x))
        c2.close()
    except Exception as e:
        print(f"{db}: {e}")
