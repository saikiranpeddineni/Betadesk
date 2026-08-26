"""Minute-by-minute forensics for Aug-24 trades: validation, MFE/MAE, exit checks, entry context."""
import sqlite3
from datetime import datetime, UTC

con = sqlite3.connect(r"data/alphadesk.db")
bc = sqlite3.connect(r"data/bars_cache.db")

TRADES = [
    # sym, strategy, side, entry_iso(real fill), entry_px, exit_iso, exit_px, qty, stop, pnl_db
    ("AMD",  "orb",          "short", "2026-08-24T13:53:15", 452.85,   "2026-08-24T14:30:11", 456.45,  54,  456.21, -194.40),
    ("MU",   "orb",          "short", "2026-08-24T14:03:16", 890.2452, "2026-08-24T14:21:44", 897.95,  27,  897.89, -208.03),
    ("TSLA", "rsi2_reversion","short","2026-08-24T14:09:05", 353.91,   "2026-08-24T14:15:10", 354.11,  69,  355.31, -13.80),
    ("NVDA", "orb",          "short", "2026-08-24T14:17:16", 208.9598, "2026-08-24T14:31:20", 209.7564,117, 209.72, -93.20),
    ("AAPL", "orb",          "long",  "2026-08-24T14:01:09", 312.65,   "2026-08-24T15:08:17", 311.9831, 78, 311.56, -52.02),
    ("MU",   "gap_and_go",   "short", "2026-08-24T15:22:14", 896.51,   "2026-08-24T15:28:45", 899.37,  27,  None,   -77.22),
    ("LUNR", "bb_squeeze",   "short", "2026-08-24T17:56:11", 16.78,    "2026-08-24T18:05:58", 16.83,  1451, None,   -72.55),
]

def bars(sym, lo=None, hi=None):
    rows = bc.execute(
        "SELECT ts, open, high, low, close, volume FROM bars WHERE symbol=? AND tf='1Min' ORDER BY ts", (sym,)
    ).fetchall()
    out = []
    for ts, o, h, l, c, v in rows:
        t = datetime.fromtimestamp(ts / 1000 if ts > 1e12 else ts, tz=UTC)
        if lo and t < lo:
            continue
        if hi and t > hi:
            continue
        out.append((t, o, h, l, c, v))
    return out


def fmt_pnl(x):
    return f"{x:+8.2f}"


print("#" * 110)
for sym, strat, side, e_iso, e_px, x_iso, x_px, qty, stop, pnl_db in TRADES:
    e_t = datetime.fromisoformat(e_iso).replace(tzinfo=UTC)
    x_t = datetime.fromisoformat(x_iso).replace(tzinfo=UTC)
    sgn = -1 if side == "short" else 1  # pnl = sgn*(px - e_px)*qty ... short: (e-x)*qty -> sgn=-1 gives (x-e)*qty*-1
    hold_min = int((x_t - e_t).total_seconds() // 60)

    all_b = bars(sym, datetime(2026, 8, 24, 13, 25, tzinfo=UTC), datetime(2026, 8, 24, 20, 5, tzinfo=UTC))
    day_open_b = all_b[0]
    # session VWAP up to exit
    pv = vv = 0.0
    for t, o, h, l, c, v in all_b:
        if t <= x_t:
            tp = (h + l + c) / 3
            pv += tp * v
            vv += v
    vwap = pv / vv if vv else float("nan")
    or_hi = max(b[2] for b in all_b if b[0] < datetime(2026, 8, 24, 13, 45, tzinfo=UTC))
    or_lo = min(b[3] for b in all_b if b[0] < datetime(2026, 8, 24, 13, 45, tzinfo=UTC))
    pre = [b for b in all_b if b[0] <= e_t]
    lod_pre = min(b[3] for b in pre)
    hod_pre = max(b[2] for b in pre)
    chg_from_open = (e_px / day_open_b[1] - 1) * 100

    print(f"\n===== {sym} {side.upper()} ({strat})  entry {e_iso[-8:]} @ {e_px}  exit {x_iso[-8:]} @ {x_px}  hold {hold_min}m =====")
    print(f"  CONTEXT @entry: open={day_open_b[1]:.2f} ({chg_from_open:+.2f}% from open) | VWAP={vwap:.2f} "
          f"(entry {'+' if e_px>vwap else ''}{e_px-vwap:.2f} / {(e_px/vwap-1)*100:+.2f}% vs VWAP) | OR(9:30-9:45) hi/lo={or_hi:.2f}/{or_lo:.2f} | "
          f"pre-exit HOD/LOD={hod_pre:.2f}/{lod_pre:.2f}")
    dist_lod = (e_px - lod_pre) / e_px * 100
    dist_vwap_r = abs(e_px - vwap) / ((hod_pre - lod_pre) or 1e-9) * 100
    print(f"  entry is {dist_lod:.2f}% above session-low, VWAP distance = {dist_vwap_r:.0f}% of intraday range so far")

    eb = [b for b in all_b if b[0] <= e_t][-1]
    xb = [b for b in all_b if b[0] >= x_t][0] if any(b[0] >= x_t for b in all_b) else None
    ok_entry = eb[3] - 0.02 <= e_px <= eb[2] + 0.02
    print(f"  VALIDATE entry bar {eb[0].strftime('%H:%M')} range [{eb[3]:.2f}-{eb[2]:.2f}] contains fill: {ok_entry}")
    if xb:
        print(f"  VALIDATE exit bar {xb[0].strftime('%H:%M')} range [{xb[3]:.2f}-{xb[2]:.2f}] contains fill: {xb[3]-0.05 <= x_px <= xb[2]+0.05}")
    if stop:
        slippage = (x_px - stop) * (-sgn if False else 1) if side == 'short' else (stop - x_px)
        hit_bar = next((b for b in all_b if b[0] >= e_t and ((b[2] >= stop) if side == 'short' else (b[3] <= stop))), None)
        print(f"  stop={stop} first touched by bar {hit_bar[0].strftime('%H:%M') if hit_bar else '??'} | exit-vs-stop slip={slippage:+.4f}/sh (${slippage*qty:+.2f})")
    print(f"  VALIDATE PnL recomputed = {(x_px - e_px) * qty * (1 if side=='long' else -1):+.2f} vs DB {pnl_db:+.2f}")

    # minute by minute
    hold = [b for b in all_b if e_t <= b[0] <= x_t]
    mfe = mae = 0.0
    mfe_at = mae_at = None
    ever_pos = False
    print("  --- minute-by-minute unrealized PnL (close-based; hi/lo = intrabar extreme) ---")
    line = []
    for i, (t, o, h, l, c, v) in enumerate(hold):
        best = (e_px - l) if side == "short" else (h - e_px)
        worst = (h - e_px) if side == "short" else (e_px - l)
        pnl_c = (c - e_px) * qty * (1 if side == "long" else -1)
        mfe_i, mae_i = best * qty, worst * qty
        if mfe_i > mfe:
            mfe, mfe_at = mfe_i, t
        if mae_i > mae:
            mae, mae_at = mae_i, t
        if pnl_c > 0 or mfe_i > 50:
            ever_pos = True
        line.append(f"  {t.strftime('%H:%M')} cl={c:8.2f} pnl{fmt_pnl(pnl_c)}  best{fmt_pnl(mfe_i)} worst{fmt_pnl(mae_i)}")
    for ln in line[:hold_min+1]:
        pass
    print("\n".join(line))
    r_unit = abs(e_px - stop) if stop else abs(e_px - x_px)
    print(f"  >>> MFE {fmt_pnl(mfe)} @ {mfe_at.strftime('%H:%M') if mfe_at else '-'} | MAE {fmt_pnl(mae)} @ {mae_at.strftime('%H:%M') if mae_at else '-'} | EVER PROFITABLE(close): {'YES' if mfe>0 else 'NO'}")
    print(f"  >>> MFE = {abs(mfe)/ (r_unit*qty) if r_unit else 0:.2f}R  | MAE = {abs(mae)/(r_unit*qty) if r_unit else 0:.2f}R")

    # post exit path
    post = [b for b in all_b if x_t < b[0] <= datetime(2026, 8, 24, 20, 0, tzinfo=UTC)]
    if post:
        p30 = [b for b in post if b[0] <= datetime(2026, 8, 24, 20, 0, tzinfo=UTC)]
        hi30 = max(b[2] for b in p30); lo30 = min(b[3] for b in p30)
        last = post[-1][4]
        would_be = (last - x_px) * qty * (1 if side == "long" else -1)
        back_to_entry = (lo30 <= e_px <= hi30) if side == 'short' else (lo30 <= e_px <= hi30)
        print(f"  POST-EXIT 30m: hi={hi30:.2f} lo={lo30:.2f} close@EOD={last:.2f} | holding to EOD instead: {would_be:+.2f} | price revisited entry: {back_to_entry}")

print()
print("=" * 110)
tot = sum(t[-1] for t in TRADES)
print(f"TOTAL DB PNL AUG 24: {tot:+.2f} across {len(TRADES)} trades, wins: {sum(1 for t in TRADES if t[-1]>0)}")
