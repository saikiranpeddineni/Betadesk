import sqlite3
import json

conn = sqlite3.connect("data/alphadesk.db")
rows = conn.execute("""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at LIKE '2026-09-09%' AND symbol IN ('TYRA', 'SIG', 'INTC', 'CRWD')
ORDER BY exit_at
""").fetchall()

for r in rows:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    print(f"=== {sym} ===")
    print("Strategy:", d.get("strategy"))
    print("Side:", d.get("side"))
    print("Entry at:", d.get("entry_at"), "Price:", d.get("entry_price"))
    print("Exit at:", exit_at, "Price:", d.get("exit_price"))
    print("Qty:", d.get("qty"))
    print("PnL:", pnl)
    print("R-multiple:", d.get("r_multiple"))
    print("Stop Loss in payload:", d.get("stop_loss"))
    print("Take Profit in payload:", d.get("take_profit"))
    print("Exit Reason:", d.get("exit_reason"))
    print("Metadata:", d.get("metadata"))

print("\n=== ORDERS FOR TODAY ===")
orders = conn.execute("""
SELECT id, ts, payload
FROM orders
WHERE ts LIKE '2026-09-09%'
ORDER BY ts
""").fetchall()
print("\n=== EQUITY SNAPSHOTS ===")
snaps = conn.execute("SELECT * FROM equity_snapshots WHERE ts LIKE '2026-09-09%' ORDER BY ts DESC LIMIT 5").fetchall()
for s in snaps:
    print(s)
conn.close()
