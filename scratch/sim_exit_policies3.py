"""Round 3: combined INTELLIGENT exit policy vs actual.

Policy P*:
  stop_dist = max(original_stop_dist, 0.25 * day_range_at_entry)   # vol-scaled minimum
  TIME STOP: if best favorable excursion < 0.5R after 10 minutes -> exit at market
  TRAIL: once >= +0.5R seen, trail at max(3*ATR14, 0.6*R_unit); BE at +0.75R; EOD flat
"""
import sqlite3
from datetime import datetime, UTC

bc = sqlite3.connect(r"data/bars_cache.db")
QTY = {"AMD": 54, "MU": 27, "TSLA": 69, "NVDA": 117, "AAPL": 78, "LUNR": 1451}
TRADES = [
    ("AMD",  "short", "2026-08-24T13:53:15", 452.85,   456.21),
    ("MU",   "short", "2026-08-24T14:03:16", 890.2452, 897.89),
    ("TSLA", "short", "2026-08-24T14:09:05", 353.91,   355.31),
    ("NVDA", "short", "2026-08-24T14:17:16", 208.9598, 209.72),
    ("AAPL", "long",  "2026-08-24T14:01:09", 312.65,   311.56),
    ("MU",   "short", "2026-08-24T15:22:14", 896.51,   None),
    ("LUNR", "short", "2026-08-24T17:56:11", 16.78,    None),
]
for i, t in enumerate(TRADES):
    if t[4] is None:
        d = abs((-194.40, -208.03, -13.80, -93.20, -52.02, -77.22, -72.55)[i]) / QTY[t[0]] / 1.05
        TRADES[i] = (*t[:4], round(t[3] + (d if t[1] == "short" else -d), 4))
ACT_PNL = {"AMD 13:53": -194.40, "MU 14:03": -208.03, "TSLA 14:09": -13.80, "NVDA 14:17": -93.20,
           "AAPL 14:01": -52.02, "MU 15:22": -77.22, "LUNR 17:56": -72.55}
EOD = datetime(2026, 8, 24, 20, 0, tzinfo=UTC)
DAY0 = datetime(2026, 8, 24, 13, 25, tzinfo=UTC)


def load(sym):
    rows = bc.execute("SELECT ts, open, high, low, close, volume FROM bars WHERE symbol=? AND tf='1Min' ORDER BY ts", (sym,)).fetchall()
    return [(datetime.fromtimestamp(ts / 1000 if ts > 1e12 else ts, tz=UTC), o, h, l, c, v)
            for ts, o, h, l, c, v in rows]


def atr_series(bars, n=14):
    trs, prev = [], bars[0][4]
    for b in bars:
        trs.append(max(b[2] - b[3], abs(b[2] - prev), abs(b[3] - prev)))
        prev = b[4]
    out, win = [], []
    for tr in trs:
        win.append(tr)
        if len(win) > n:
            win.pop(0)
        out.append(sum(win) / len(win))
    return out


def smart(sym, side, e_iso, e_px, stop):
    bars = [b for b in load(sym) if DAY0 <= b[0] <= EOD]
    atr = atr_series(bars)
    e_i = next(i for i, b in enumerate(bars) if b[0] >= datetime.fromisoformat(e_iso).replace(tzinfo=UTC))
    sgn = 1 if side == "long" else -1
    hod = max(b[2] for b in bars[: e_i + 1]); lod = min(b[3] for b in bars[: e_i + 1])
    eff = max(abs(e_px - stop), 0.25 * (hod - lod))
    r_unit = eff
    stop_px = e_px - sgn * eff if side == "long" else e_px + eff
    best, be_done, saw_half = e_px, False, False
    for i in range(e_i, len(bars)):
        t, o, h, l, c, v = bars[i]
        # stop check (existing stop)
        if (side == "short" and h >= stop_px) or (side == "long" and l <= stop_px):
            return stop_px, t, "stop"
        best = min(best, l) if side == "short" else max(best, h)
        r_now = (best - e_px) * sgn / r_unit
        saw_half = saw_half or r_now >= 0.5
        # TIME STOP: 10 minutes gone, never reached +0.5R -> leave
        if not saw_half and (t - bars[e_i][0]).total_seconds() >= 600:
            return c, t, "time"
        if not be_done and r_now >= 0.75:
            stop_px, be_done = e_px, True
        if saw_half:
            cand_d = max(3.0 * atr[i], 0.6 * r_unit)
            cand = best + cand_d if side == "short" else best - cand_d
            stop_px = min(stop_px, cand) if side == "short" else max(stop_px, cand)
        if t >= EOD:
            return c, t, "EOD"
    return c, bars[-1][0], "EOF"


print(f"{'trade':14s} {'ACTUAL':>9s} | {'SMART':>9s} {'why':>5s} {'at':>5s} | note")
tot_a = tot_s = 0.0
for sym, side, e_iso, e_px, stop in TRADES:
    qty, dirn = QTY[sym], 1 if side == "long" else -1
    key = f"{sym} {e_iso[-8:-3]}"
    act = ACT_PNL[key]
    px, t, why = smart(sym, side, e_iso, e_px, stop)
    p = (px - e_px) * qty * dirn
    tot_a += act; tot_s += p
    print(f"{key:14s} {act:>9.2f} | {p:>9.2f} {why:>5s} {t.strftime('%H:%M'):>5s} | eff_R=${abs(e_px-(e_px-dirn*abs(e_px-stop))):.2f}")
print("-" * 70)
print(f"{'TOTAL':14s} {tot_a:>9.2f} | {tot_s:>9.2f}")
