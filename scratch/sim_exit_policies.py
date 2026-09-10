"""Simulate intelligent exit/re-entry policies on Aug-24 1-min bars for all 7 trades.

Policies per trade:
  ACT   = what actually happened (DB)
  WT    = Wide stop (max(2*barATR, 30% of day-range)) + chandelier trail 3*ATR + BE at +0.75R + EOD flat
  WV    = WT but thesis exit: close crossing VWAP against position ends trade
  RE    = after actual exit, ONE re-entry on bounce-failure (close < bounce_peak - 0.5*ATR and correct side of VWAP), managed like WT
"""
import sqlite3
from datetime import datetime, UTC

bc = sqlite3.connect(r"data/bars_cache.db")

TRADES = [
    ("AMD",  "short", "2026-08-24T13:53:15", 452.85,   456.21, "2026-08-24T14:30:11", 456.45),
    ("MU",   "short", "2026-08-24T14:03:16", 890.2452, 897.89, "2026-08-24T14:21:44", 897.95),
    ("TSLA", "short", "2026-08-24T14:09:05", 353.91,   355.31, "2026-08-24T14:15:10", 354.11),
    ("NVDA", "short", "2026-08-24T14:17:16", 208.9598, 209.72, "2026-08-24T14:31:20", 209.7564),
    ("AAPL", "long",  "2026-08-24T14:01:09", 312.65,   311.56, "2026-08-24T15:08:17", 311.9831),
    ("MU",   "short", "2026-08-24T15:22:14", 896.51,   None,   "2026-08-24T15:28:45", 899.37),
    ("LUNR", "short", "2026-08-24T17:56:11", 16.78,    None,   "2026-08-24T18:05:58", 16.83),
]
# fill missing initial stops from realized loss / qty
QTY = {"AMD":54, "MU":27, "TSLA":69, "NVDA":117, "AAPL":78, "LUNR":1451}
PNL = [(-194.40), (-208.03), (-13.80), (-93.20), (-52.02), (-77.22), (-72.55)]
for i, t in enumerate(TRADES):
    if t[4] is None:
        sym = t[0]
        dist = abs(PNL[i]) / QTY[sym] / 1.01  # approx r_multiple~1.01-1.25; close enough for sim
        TRADES[i] = (t[0], t[1], t[2], t[3], round(t[3] + dist, 4) if t[1] == "short" else round(t[3] - dist, 4), t[5], t[6])

EOD = datetime(2026, 8, 24, 20, 0, tzinfo=UTC)


def load(sym):
    rows = bc.execute(
        "SELECT ts, open, high, low, close FROM bars WHERE symbol=? AND tf='1Min' ORDER BY ts", (sym,)
    ).fetchall()
    out = []
    for ts, o, h, l, c in rows:
        t = datetime.fromtimestamp(ts / 1000 if ts > 1e12 else ts, tz=UTC)
        out.append((t, o, h, l, c))
    return [(t, o, h, l, c) for (t, o, h, l, c) in out]


def atr_series(bars, n=14):
    trs = []
    prev_c = bars[0][4]
    for (t, o, h, l, c) in bars:
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(tr)
        prev_c = c
    out, rolling = [], []
    for tr in trs:
        rolling.append(tr)
        if len(rolling) > n:
            rolling.pop(0)
        out.append(sum(rolling) / len(rolling))
    return out


def run_policy(sym, side, entry_dt, entry_px, init_stop, bars, atr, mode):
    """mode: 'WT' or 'WV'. Returns dict."""
    sgn = 1 if side == "long" else -1
    e_i = next(i for i, b in enumerate(bars) if b[0] >= entry_dt)
    pv = vv = 0.0
    vwap_at = {}
    for i, (t, o, h, l, c) in enumerate(bars):
        tp = (h + l + c) / 3
        pv += tp * 1000  # volume unknown here; VWAP proxy via typical-price cum avg is fine w/o vol weighting
        vv += 1000
        vwap_at[i] = pv / vv
    # day range up to entry
    hod = max(b[2] for b in bars[: e_i + 1])
    lod = min(b[3] for b in bars[: e_i + 1])
    day_rng = hod - lod
    atr_e = atr[e_i]
    stop_dist = max(2.0 * atr_e, 0.30 * day_rng)
    stop = entry_px + sgn * stop_dist * (-1 if side == "long" else 1) * -1  # placeholder
    stop = entry_px - sgn * stop_dist if side == "long" else entry_px + stop_dist
    r_unit = stop_dist
    best = entry_px  # best favorable price
    be_done = False
    for i in range(e_i, len(bars)):
        t, o, h, l, c = bars[i]
        # 1) check stop on this bar (existing stop from prior bars)
        if (side == "short" and h >= stop) or (side == "long" and l <= stop):
            return {"mode": mode, "exit_t": t, "exit_px": stop, "why": "stop",
                    "heat": (max(b[2] for b in bars[e_i:i+1] if side=='short') if side=='short' else 0)}
        # 2) thesis exit on VWAP cross (WV only), starting from the bar after entry
        if mode == "WV" and i > e_i:
            if (side == "short" and c > vwap_at[i]) or (side == "long" and c < vwap_at[i]):
                return {"mode": mode, "exit_t": t, "exit_px": c, "why": "vwap_cross"}
        # 3) update best / BE / trail AFTER survival
        best = min(best, l) if side == "short" else max(best, h)
        unreal_r = (entry_px - best) * sgn / r_unit if False else ((best - entry_px) * (1 if side == 'long' else -1)) / r_unit
        if not be_done and unreal_r >= 0.75:
            stop = entry_px if side == "short" else entry_px
            stop = min(stop, entry_px) if side == "short" else max(stop, entry_px)
            be_done = True
        cand = best + 3.0 * atr[i] if side == "short" else best - 3.0 * atr[i]
        if side == "short":
            stop = min(stop, cand)
        else:
            stop = max(stop, cand)
        if t >= EOD or i == len(bars) - 1:
            return {"mode": mode, "exit_t": t, "exit_px": c, "why": "EOD"}
    return {}


def run_reentry(sym, side, exit_after_dt, bars, atr):
    """One re-entry on bounce failure after actual exit. Managed like WT."""
    sgn = -1 if side == "short" else 1
    start_i = next(i for i, b in enumerate(bars) if b[0] > exit_after_dt)
    peak = bars[start_i][2] if side == "short" else bars[start_i][3]
    e_i = None
    for i in range(start_i, len(bars)):
        t, o, h, l, c = bars[i]
        peak = max(peak, h) if side == "short" else min(peak, l)
        trig = peak - 0.5 * atr[i] if side == "short" else peak + 0.5 * atr[i]
        if e_i is None:
            if (side == "short" and c < trig) or (side == "long" and c > trig):
                e_i, entry_px = i, c
                hod = max(b[2] for b in bars[: i + 1]); lod = min(b[3] for b in bars[: i + 1])
                stop_dist = max(2.0 * atr[i], 0.30 * (hod - lod))
                stop = entry_px + stop_dist if side == "short" else entry_px - stop_dist
                r_unit = stop_dist
                best = entry_px
                be_done = False
                continue
        else:
            if (side == "short" and h >= stop) or (side == "long" and l <= stop):
                return {"mode": "RE", "exit_t": t, "exit_px": stop, "why": "re-stop"}
            best = min(best, l) if side == "short" else max(best, h)
            unreal_r = ((best - entry_px) * (1 if side == "long" else -1)) / r_unit
            if not be_done and unreal_r >= 0.75:
                stop = entry_px
                be_done = True
            cand = best + 3.0 * atr[i] if side == "short" else best - 3.0 * atr[i]
            stop = min(stop, cand) if side == "short" else max(stop, cand)
            if t >= EOD:
                return {"mode": "RE", "exit_t": t, "exit_px": c, "why": "EOD"}
    return {"mode": "RE", "exit_t": None}


print(f"{'trade':28s} {'ACTUAL':>10s} | {'WT wide+trail':>13s} {'exit':>6s} | {'WV wide+vwap':>13s} {'exit':>6s} | {'RE re-entry':>11s} {'exit':>6s}")
tot = {"ACT": 0.0, "WT": 0.0, "WV": 0.0, "RE": 0.0}
for idx, (sym, side, e_iso, e_px, stop, x_iso, x_px) in enumerate(TRADES):
    qty = QTY[sym]
    e_t = datetime.fromisoformat(e_iso).replace(tzinfo=UTC)
    x_t = datetime.fromisoformat(x_iso).replace(tzinfo=UTC)
    bars = load(sym)
    bars = [b for b in bars if datetime(2026, 8, 24, 13, 25, tzinfo=UTC) <= b[0] <= EOD]
    atr = atr_series(bars)
    dirn = 1 if side == "long" else -1

    act = (x_px - e_px) * qty * dirn
    res = {}
    for mode in ("WT", "WV"):
        r = run_policy(sym, side, e_t, e_px, stop, bars, atr, mode)
        res[mode] = r
    re_r = run_reentry(sym, side, x_t, bars, atr)
    res["RE"] = re_r

    def pnl(r):
        if not r or r.get("exit_px") is None:
            return float("nan"), "-"
        return (r["exit_px"] - e_px) * qty * dirn, r["exit_t"].strftime("%H:%M")

    wt_pnl, wt_x = pnl(res["WT"]); wv_pnl, wv_x = pnl(res["WV"]); re_pnl, re_x = pnl(res["RE"])
    tot["ACT"] += act; tot["WT"] += wt_pnl; tot["WV"] += wv_pnl
    if not (re_pnl != re_pnl):
        tot["RE"] += re_pnl
    print(f"{sym+' '+side+' '+e_iso[-8:]:28s} {act:>10.2f} | {wt_pnl:>13.2f} {wt_x:>6s} | {wv_pnl:>13.2f} {wv_x:>6s} | {re_pnl:>11.2f} {re_x:>6s}")

print("-" * 110)
print(f"{'TOTAL':28s} {tot['ACT']:>10.2f} | {tot['WT']:>13.2f} {'':>6s} | {tot['WV']:>13.2f} {'':>6s} | {tot['RE']:>11.2f}")
