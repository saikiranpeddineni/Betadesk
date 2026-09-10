import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

con = sqlite3.connect("data/alphadesk.db")
rows = con.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades ORDER BY exit_at DESC LIMIT 50").fetchall()

print(f"Loaded {len(rows)} recent trades")
for r in rows[:20]:
    t_id, exit_at, sym, pnl, mode, payload_str = r
    d = json.loads(payload_str) if payload_str else {}
    entry_at = d.get("entry_at", "")
    strat = d.get("strategy", "")
    reason = d.get("exit_reason", "")
    
    # Parse exit_at
    try:
        if "T" in exit_at:
            dt_exit = datetime.fromisoformat(exit_at.replace("Z", "+00:00"))
        else:
            dt_exit = datetime.strptime(exit_at, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        dt_exit_et = dt_exit.astimezone(ET)
        exit_et_str = dt_exit_et.strftime("%Y-%m-%d %H:%M:%S ET")
        session_et = dt_exit_et.date().isoformat()
    except Exception as exc:
        exit_et_str = exit_at
        session_et = exit_at[:10]
        
    print(f"Exit (UTC): {exit_at:<26} | Exit (ET): {exit_et_str:<22} | SessionET: {session_et} | {sym:<5} | PnL: ${pnl:>8.2f} | Strat: {strat:<16} | {reason[:35]}")
