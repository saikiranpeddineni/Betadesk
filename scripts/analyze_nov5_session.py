"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import json
import re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent

LOG_PATH = ROOT / "data" / "logs" / "alphadesk.log"
TARGET_TRADES = [
    {"sym": "NET", "side": "long", "entry": 240.91, "exit": 237.56, "pnl": -184.30, "entry_et": "10:32", "exit_et": "11:10"},
    {"sym": "QQQ", "side": "long", "entry": 660.85, "exit": 653.28, "pnl": -242.10, "entry_et": "10:31", "exit_et": "10:56"},
    {"sym": "NBIS", "side": "long", "entry": 124.80, "exit": 115.74, "pnl": -661.74, "entry_et": "10:04", "exit_et": "10:55"},
    {"sym": "MU", "side": "long", "entry": 695.45, "exit": 695.09, "pnl": -4.65, "entry_et": "10:29", "exit_et": "10:35"},
    {"sym": "QQQ", "side": "short", "entry": 653.28, "exit": 662.30, "pnl": -288.58, "entry_et": "10:56", "exit_et": "11:35"},
    {"sym": "COST", "side": "long", "entry": 1077.25, "exit": 1066.31, "pnl": -218.81, "entry_et": "10:16", "exit_et": "11:24"},
    {"sym": "MRVL", "side": "long", "entry": 140.75, "exit": 141.75, "pnl": 8.00, "entry_et": "11:14", "exit_et": "11:19"},
    {"sym": "NET", "side": "short", "entry": 237.57, "exit": 242.50, "pnl": -271.09, "entry_et": "11:10", "exit_et": "11:18"},
    {"sym": "CRWD", "side": "short", "entry": 215.26, "exit": 219.38, "pnl": -288.25, "entry_et": "11:03", "exit_et": "11:17"},
    {"sym": "META", "side": "short", "entry": 592.13, "exit": 601.72, "pnl": -220.47, "entry_et": "10:55", "exit_et": "11:14"},
    {"sym": "PEP", "side": "long", "entry": 145.16, "exit": 144.22, "pnl": -145.17, "entry_et": "11:06", "exit_et": "11:13"},
    {"sym": "CL", "side": "long", "entry": 100.79, "exit": 100.56, "pnl": -49.91, "entry_et": "10:39", "exit_et": "11:11"},
    {"sym": "ACN", "side": "long", "entry": 270.41, "exit": 267.82, "pnl": -210.09, "entry_et": "10:35", "exit_et": "11:10"}
]

def main():
    with open(LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()
        
    session_lines = lines[26704:]
    print(f"Total lines in Nov 5 RTH session: {len(session_lines)}")
    
    # 1. Timeline of all submitted orders and fills
    orders = []
    reconciles = []
    stops = []
    closes = []
    
    for l in session_lines:
        line = l.strip()
        if "Submitted" in line:
            orders.append(line)
        elif "Reconciled offline" in line:
            reconciles.append(line)
        elif "Closed" in line and "P&L" in line:
            closes.append(line)
        elif "protective stop" in line or "tightening stop" in line or "stop dist" in line:
            stops.append(line)
            
    print(f"\n--- TOTAL ORDERS SUBMITTED: {len(orders)} ---")
    for o in orders:
        print("  ", o)
        
    print(f"\n--- TOTAL CLOSED TRADES: {len(closes)} ---")
    for c in closes:
        print("  ", c)
        
    print(f"\n--- TOTAL RECONCILED OFFLINE: {len(reconciles)} ---")
    for r in reconciles:
        print("  ", r)

if __name__ == "__main__":
    main()
