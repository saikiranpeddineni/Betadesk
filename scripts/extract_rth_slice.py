"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import re
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent

LOG_PATH = ROOT / "data" / "logs" / "alphadesk.log"
SYMBOLS = ["NBIS", "QQQ", "NET", "MU", "COST", "MRVL", "CRWD", "META", "PEP", "CL", "ACN"]

with open(LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
    lines = f.readlines()

# Filter lines between 20:00 and 22:30 IST on 2026-11-05
rth_lines = []
for l in lines:
    if "2026-11-05 20:" in l or "2026-11-05 21:" in l or "2026-11-05 22:" in l:
        rth_lines.append(l.strip())

print(f"Total lines in Nov 5 morning RTH window: {len(rth_lines)}")

# Save to a scratch file so we can analyze cleanly
(ROOT / "scratch").mkdir(parents=True, exist_ok=True)
with open(ROOT / "scratch" / "nov5_rth_log_slice.txt", "w", encoding="utf-8") as f:
    for l in rth_lines:
        f.write(l + "\n")

# Print per symbol breakdown
for sym in SYMBOLS:
    print(f"\n==================== {sym} TIMELINE ====================")
    sym_lines = [l for l in rth_lines if re.search(rf"\b{sym}\b", l)]
    for l in sym_lines:
        # Ignore raw scanner list prints unless relevant
        if "[Stage2] Selected 50" in l or "Live movers" in l:
            continue
        print(l)
