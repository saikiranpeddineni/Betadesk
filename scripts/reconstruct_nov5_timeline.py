"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import re
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
from datetime import datetime, timedelta

def main():
    with open(ROOT / "scratch" / "nov5_rth_log_slice.txt", "r", encoding="utf-8") as f:
        lines = f.readlines()
        
    events = []
    
    for line in lines:
        # Match timestamp: 2026-11-05 HH:MM:SS
        m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ (\w+)\s+alphadesk: (.*)", line)
        if not m:
            continue
        ts_str, level, msg = m.groups()
        # ts_str is in IST (+05:30)
        dt_ist = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        # ET is IST - 10.5 hours (or UTC - 5)
        dt_et = dt_ist - timedelta(hours=10, minutes=30)
        et_time_str = dt_et.strftime("%H:%M:%S")
        
        # Categorize
        if "Submitted" in msg:
            events.append((et_time_str, "ORDER_SUBMITTED", msg))
        elif "Closed" in msg and "P&L" in msg:
            events.append((et_time_str, "TRADE_CLOSED", msg))
        elif "CRITICAL" in msg or "Reconciled offline" in msg:
            events.append((et_time_str, "SYSTEM_EVENT", msg))
        elif "GEMINI APPROVED" in msg:
            events.append((et_time_str, "SIGNAL_APPROVED", msg))
        elif "GEMINI REJECTED" in msg:
            events.append((et_time_str, "SIGNAL_REJECTED", msg))
        elif "profit floor" in msg or "ratcheted" in msg or "tightening stop" in msg:
            events.append((et_time_str, "STOP_MGMT", msg))
            
    print(f"Total structured events: {len(events)}")
    
    # Print chronological timeline between 09:30 ET and 12:00 ET
    print("\n================ CHRONOLOGICAL EVENT TIMELINE (ET) ================")
    for et_time, cat, msg in events:
        if "09:30:00" <= et_time <= "12:00:00":
            # Highlight target symbols
            is_target = any(s in msg for s in ["NBIS", "QQQ", "NET", "MU", "COST", "MRVL", "CRWD", "META", "PEP", "CL", "ACN", "SPY"])
            prefix = ">>> " if is_target else "    "
            print(f"{prefix}[{et_time} ET] [{cat:<15}] {msg}")

if __name__ == "__main__":
    main()
