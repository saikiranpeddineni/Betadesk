import sqlite3
import json

c = sqlite3.connect("data/alphadesk.db")
rows = c.execute("SELECT id, exit_at, symbol, pnl, payload FROM trades WHERE exit_at LIKE '2026-09-02%'").fetchall()

print(f"Total trades on Sep 2: {len(rows)}")
for r in rows:
    t_id, exit_at, sym, pnl, p_str = r
    d = json.loads(p_str) if p_str else {}
    strat = d.get("strategy")
    reason = d.get("reason", d.get("exit_reason"))
    entry_p = d.get("entry_price")
    exit_p = d.get("exit_price")
    facts = d.get("facts", {})
    vz = facts.get("volume_z") or d.get("volume_z")
    print(f"{exit_at[11:19]} {sym:<5} {strat:<16} PnL: ${pnl:+7.2f} | vol_z: {vz} | facts: {facts}")

