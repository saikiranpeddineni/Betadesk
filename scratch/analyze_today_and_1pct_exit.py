import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone, time, timedelta
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")
con_db = sqlite3.connect("data/alphadesk.db")
con_cache = sqlite3.connect("data/bars_cache.db")

# 1. Inspect today's 4 losing trades in detail
today_trades = [
    {"sym": "SIG", "side": "long", "entry": 98.44, "exit": 96.68, "qty": 235, "pnl": -413.60, "pct": -1.79, "r": -0.8, "time": "10:01 ET"},
    {"sym": "INTC", "side": "long", "entry": 105.47, "exit": 104.92, "qty": 218, "pnl": -121.03, "pct": -0.53, "r": -0.6, "time": "10:04 ET"},
    {"sym": "CRWD", "side": "short", "entry": 210.13, "exit": 210.40, "qty": 110, "pnl": -29.70, "pct": -0.13, "r": -0.2, "time": "09:57 ET"},
    {"sym": "TYRA", "side": "short", "entry": 19.50, "exit": 20.07, "qty": 1175, "pnl": -669.75, "pct": -2.92, "r": -0.63, "time": "09:57 ET"},
]

print("=== TODAY'S 4 LOSING TRADES ===")
for t in today_trades:
    sym = t["sym"]
    entry = t["entry"]
    exit_px = t["exit"]
    qty = t["qty"]
    pnl = t["pnl"]
    pct = t["pct"]
    r = t["r"]
    
    # What was the implied 1.0R stop distance?
    implied_stop_dist = abs(entry - exit_px) / abs(r) if r != 0 else 0
    implied_stop_pct = (implied_stop_dist / entry) * 100
    implied_total_risk = implied_stop_dist * qty
    
    # What if we had cut at exactly -1.0% price move?
    exit_1pct = entry * (0.99 if t["side"] == "long" else 1.01)
    pnl_1pct = -0.01 * entry * qty
    savings_1pct = pnl_1pct - pnl
    
    print(f"{sym} ({t['side']}): Entry={entry}, Exit={exit_px} ({pct:.2f}%)")
    print(f"   Realized P&L: ${pnl:.2f} (R={r})")
    print(f"   Implied 1.0R Stop Distance: ${implied_stop_dist:.2f} ({implied_stop_pct:.2f}% of price)")
    print(f"   Implied Dollar Risk: ${implied_total_risk:.2f}")
    print(f"   If Cut at -1.0% Price Move: Exit={exit_1pct:.2f}, P&L=${pnl_1pct:.2f}, Difference: ${savings_1pct:+.2f}")
    print()

