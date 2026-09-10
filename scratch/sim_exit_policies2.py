"""Round 2: exit-policy simulation with sane trail mechanics.

TRAIL rule (all managed policies): trail only AFTER trade has seen >= +0.5R;
   trail distance = max(3*ATR14, 0.6*initial_stop_dist); BE stop at +0.75R; EOD flat.

Policies:
  ACT  actual outcome
  VW   ORIGINAL stop + thesis exit on close crossing VWAP against position
  TL   ORIGINAL stop + trail-after-0.5R mechanics
  RE   ONE re-entry after actual exit on bounce-failure; wide structural stop + same trail
"""
import sqlite3
from datetime import datetime, UTC

bc = sqlite3.connect(r"data/bars_cache.db")
QTY = {"AMD": 54, "MU": 27, "TSLA": 69, "NVDA": 117, "AAPL": 78, "LUNR": 1451}
TRADES = [
    ("AMD",  "short", "2026-08-24T13:53:15", 452.85,   456.21, "2026-08-24T14:30:11", 456.45),
    ("MU",   "short", "2026-08-24T14:03:16", 890.2452, 897.89, "2026-08-24T14:21:44", 897.95),
    ("TSLA", "short", "2026-08-24T14:09:05", 353.91,   355.31, "2026-08-24T14:15:10", 354.11),
    ("NVDA", "short", "2026-08-24T14:17:16", 208.9598, 209.72, "2026-08-24T14:31:20", 209.7564),
    ("AAPL", "long",  "2026-08-24T14:01:09", 312.65,   311.56, "2026-08-24T15:08:17", 311.9831),
    ("MU",   "short", "2026-08-24T15:22:14", 896.51,   None,   "2026-08-24T15:28:45", 899.37),
    ("LUNR", "short", "2026-08-24T17:56:11", 16.78,    None,   "2026-08-24T18:05:58", 16.83),
]
for i, t in enumerate(TRADES):
    if t[4] is None:
        d = abs((-194.40, -208.03, -13.80, -93.20, -52.02, -77.22, -72.55)[i]) / QTY[t[0]] / 1.05
        TRADES[i] = (*t[:4], round(t[3] + (d if t[1] == "short" else -d), 4), *t[5:])

EOD = datetime(2026, 8, 24, 20, 0, tzinfo=UTC)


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


def vwaps(bars):
    pv = vv = 0.0
    out = []
    for b in bars:
        tp = (b[2] + b[3] + b[4]) / 3
        pv += tp * max(b[5], 1.0)
        vv += max(b[5], 1.0)
        out.append(pv / vv)
    return out


def manage(bars, atr, side, e_i, entry_px, stop, trail_ok=True):
    """Common management loop. Returns (exit_px, exit_t, why)."""
    sgn = 1 if side == "long" else -1
    r_unit = abs(entry_px - stop)
    best, be_done, saw_half_r = entry_px, False, False
    for i in range(e_i, len(bars)):
        t, o, h, l, c, v = bars[i]
        if (side == "short" and h >= stop) or (side == "long" and l <= stop):
            return stop, t, "stop"
        best = min(best, l) if side == "short" else max(best, h)
        r_now = (best - entry_px) * sgn / r_unit
        saw_half_r = saw_half_r or r_now >= 0.5
        if not be_done and r_now >= 0.75:
            stop, be_done = entry_px, True
        if trail_ok and saw_half_r:
            floor = 0.6 * r_unit
            cand_d = max(3.0 * atr[i], floor)
            cand = best + cand_d if side == "short" else best - cand_d
            stop = min(stop, cand) if side == "short" else max(stop, cand)
        if t >= EOD:
            return c, t, "EOD"
    return c, bars[-1][0], "EOF"


def run_original(sym, side, e_iso, e_px, stop, mode):
    bars = [b for b in load(sym) if datetime(2026, 8, 24, 13, 25, tzinfo=UTC) <= b[0] <= EOD]
    atr = atr_series(bars)
    vw = vwaps(bars)
    e_i = next(i for i, b in enumerate(bars) if b[0] >= datetime.fromisoformat(e_iso).replace(tzinfo=UTC))
    sgn = 1 if side == "long" else -1
    # VW: check original stop AND close-vs-vwap thesis exit
    if mode == "VW":
        for i in range(e_i, len(bars)):
            t, o, h, l, c, v = bars[i]
            if (side == "short" and h >= stop) or (side == "long" and l <= stop):
                return stop, t, "stop"
            if i > e_i and ((side == "short" and c > vw[i]) or (side == "long" and c < vw[i])):
                return c, t, "vwap"
            if t >= EOD:
                return c, t, "EOD"
    return manage(bars, atr, side, e_i, e_px, stop)


def run_re(sym, side, x_iso):
    """Re-enter once, after actual exit, when bounce fails: close < peak - 0.5*ATR (short)."""
    bars = [b for b in load(sym) if datetime(2026, 8, 24, 13, 25, tzinfo=UTC) <= b[0] <= EOD]
    atr = atr_series(bars)
    s_i = next(i for i, b in enumerate(bars) if b[0] > datetime.fromisoformat(x_iso).replace(tzinfo=UTC))
    sgn = -1 if side == "short" else 1
    peak = bars[s_i][2] if side == "short" else bars[s_i][3]
    for i in range(s_i, len(bars)):
        t, o, h, l, c, v = bars[i]
        peak = max(peak, h) if side == "short" else min(peak, l)
        trig = peak - 0.5 * atr[i] if side == "short" else peak + 0.5 * atr[i]
        ok_vwap = c < vwaps_local(i) if False else True
        if (side == "short" and c < trig) or (side == "long" and c > trig):
            hod = max(b[2] for b in bars[: i + 1]); lod = min(b[3] for b in bars[: i + 1])
            sd = max(2.0 * atr[i], 0.25 * (hod - lod))
            stop = c + sd if side == "short" else c - sd
            return manage(bars, atr, side, i, c, stop)
    return None, None, None


print(f"{'trade':26s} {'ACT':>8s} | {'VW orig+vwap':>12s} {'why':>5s} {'at':>5s} | {'TL orig+trail':>13s} {'why':>5s} {'at':>5s} | {'RE re-entry':>11s} {'why':>5s} {'at':>5s}")
tot = {"ACT": 0.0, "VW": 0.0, "TL": 0.0, "RE": 0.0}
for idx, (sym, side, e_iso, e_px, stop, x_iso, x_px) in enumerate(TRADES):
    qty, dirn = QTY[sym], 1 if side == "long" else -1
    act = (x_px - e_px) * qty * dirn

    vw_r = run_original(sym, side, e_iso, e_px, stop, "VW")
    tl_r = run_original(sym, side, e_iso, e_px, stop, "TL")
    re_p, re_t, re_w = run_re(sym, side, x_iso)

    def pnl(px):
        return (px - e_px) * qty * dirn if px is not None else float("nan")

    row_vw, row_tl = pnl(vw_r[0]), pnl(tl_r[0])
    tot["ACT"] += act; tot["VW"] += row_vw; tot["TL"] += row_tl
    re_txt = f"{pnl(re_p):>11.2f} {re_w or '-':>5s}" if re_p else f"{'no-signal':>11s} {'':>5s}"
    if re_p:
        tot["RE"] += pnl(re_p)
    lbl = f"{sym} {side} {e_iso[-8:]}"
    print(f"{lbl:26s} {act:>8.2f} | {row_vw:>12.2f} {vw_r[2]:>5s} {vw_r[1].strftime('%H:%M'):>5s} | "
          f"{row_tl:>13.2f} {tl_r[2]:>5s} {tl_r[1].strftime('%H:%M'):>5s} | {re_txt} {re_t.strftime('%H:%M') if re_t else '':>5s}")

print("-" * 120)
print(f"{'TOTAL':26s} {tot['ACT']:>8.2f} | {tot['VW']:>12.2f}{'':18s} | {tot['TL']:>13.2f}{'':12s} | {tot['RE']:>11.2f}")
