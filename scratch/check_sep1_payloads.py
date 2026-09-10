import sqlite3
import json

conn = sqlite3.connect("data/alphadesk.db")
for sym in ["FRVO", "ALMS", "AAPL"]:
    rows = conn.execute("SELECT payload FROM trades WHERE symbol = ? AND exit_at LIKE '2026-09-01%'", (sym,)).fetchall()
    print(f"=== {sym} PAYLOADS (Count: {len(rows)}) ===")
    for r in rows:
        d = json.loads(r[0])
        print({
            "strategy": d.get("strategy"),
            "side": d.get("side"),
            "entry_p": d.get("entry_price"),
            "exit_p": d.get("exit_price"),
            "qty": d.get("qty"),
            "pnl": d.get("pnl") or d.get("realized_pnl"),
            "stop_loss": d.get("stop_loss"),
            "r_multiple": d.get("r_multiple"),
            "exit_reason": d.get("exit_reason")
        })
conn.close()
