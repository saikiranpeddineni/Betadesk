import re

log_path = 'data/logs/alphadesk.log'
date_str = '2026-09-08'

with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
    lines = f.readlines()

sep8_lines = [line for line in lines if date_str in line]
print(f"Total log lines on {date_str}: {len(sep8_lines)}")

# Look for warnings, errors, exceptions
errors = [line for line in sep8_lines if any(k in line.lower() for k in ['error', 'exception', 'traceback', 'critical', 'fail'])]
print(f"Total error/fail lines: {len(errors)}")

# Sample errors
for e in errors[:15]:
    print("ERR:", e.strip())

# Look for square-off or EOD or runner events
eod_events = [line for line in sep8_lines if any(k in line.lower() for k in ['square', 'eod', 'close_all', 'runner', 'bank', 'trail', 'circuit'])]
print(f"\nTotal EOD/Runner/Trail events: {len(eod_events)}")
for ev in eod_events[:20]:
    print("EVT:", ev.strip())
