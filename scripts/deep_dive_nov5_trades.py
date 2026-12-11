"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import os
import re
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent

LOG_PATH = ROOT / "data" / "logs" / "alphadesk.log"
TARGET_SYMBOLS = ["NET", "QQQ", "NBIS", "MU", "COST", "MRVL", "CRWD", "META", "PEP", "CL", "ACN"]

def main():
    with open(LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()
        
    print(f"Total lines in log: {len(lines)}")
    
    # Filter lines for Nov 5
    nov5_lines = [l.strip() for l in lines if "2026-11-05" in l]
    print(f"Nov 5 lines: {len(nov5_lines)}")
    
    # Look for specific trade lifecycles
    for sym in TARGET_SYMBOLS:
        print(f"\n==================== {sym} LOGS ====================")
        sym_lines = [l for l in nov5_lines if f"[{sym}]" in l or f"'{sym}'" in l or f" {sym} " in l]
        # filter for relevant signal, entry, stop, exit, or reject lines
        keywords = ["signal", "Signal", "ORDER", "order", "fill", "Fill", "STOP", "stop", "EXIT", "exit", "PnL", "pnl", "ratchet", "council", "orb", "ORB", "vwap"]
        filtered = [l for l in sym_lines if any(k in l for k in keywords)]
        for l in filtered[-25:]: # last 25 relevant lines
            print(l)

if __name__ == "__main__":
    main()
