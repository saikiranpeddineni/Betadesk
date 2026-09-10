with open('data/logs/alphadesk.log', 'r', encoding='utf-8', errors='ignore') as f:
    lines = [line.strip() for line in f if '2026-09-08' in line]

print(f"Total lines: {len(lines)}")
with open('scratch/20260908_full_log.txt', 'w', encoding='utf-8') as f:
    for line in lines:
        f.write(line + '\n')

print("Wrote scratch/20260908_full_log.txt")

# Print session start and end lines
print("First 5 lines:")
for l in lines[:5]:
    print(" ", l)

print("\nLast 10 lines:")
for l in lines[-10:]:
    print(" ", l)
