"""Opportunity audit for 2026-08-24: how much WAS on the table?

Benchmark: a plain VWAP-regime follower (the textbook intraday trend benchmark):
  - short when price closes below falling session VWAP, cover when it closes back above
  - long mirrored
  - stop = 25% of session range beyond entry (the bot's new floor)
Reports per-symbol capture vs what the bot actually did.
"""
import sqlite3
import sys
from datetime import datetime, UTC, time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import pandas as pd

from app.indicators.ta import enrich

ET = ZoneInfo("America/New_York")
DATA = Path(__file__).resolve().parents[1] / "data"
DAY = datetime(2026, 8, 24, tzinfo=UTC)
SYMS = ["AAOI", "AAPL", "AMD", "AMZN", "CRWD", "LUNR", "META", "MSFT",
        "MU", "NBIS", "NVDA", "QQQ", "SKHY", "SNDK", "SPY", "TSLA"]
EQUITY = 98_125.14
RISK_PCT = 1.0


def load(sym):
    con = sqlite3.connect(DATA / "bars_cache.db")
    rows = con.execute(
        "SELECT ts,open,high,low,close,volume FROM bars WHERE provider='alpaca' AND symbol=? "
        "AND tf='1Min' AND ts>=? AND ts<? ORDER BY ts",
        (sym, int(DAY.timestamp()), int((datetime(2026, 8, 25, tzinfo=UTC)).timestamp())),
    ).fetchall()
    con.close()
    idx = pd.DatetimeIndex([datetime.fromtimestamp(r[0], tz=UTC) for r in rows])
    return pd.DataFrame([{"open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in rows], index=idx)


def vwap_follower(df):
    """Textbook VWAP-regime follower with 25%-of-session-range stops. Returns legs."""
    enr = enrich(df)
    dates = enr.index.tz_convert(ET).date
    today = dates[-1]
    day = enr[dates == today]
    day_hi = float(day["high"].max())
    day_lo = float(day["low"].min())
    rng = max(day_hi - day_lo, 1e-9)
    stop_dist = rng * 0.25

    pos = None  # {"side","entry","stop"}
    legs = []
    for ts, row in day.iterrows():
        et_t = ts.astimezone(ET).time()
        if not (time(9, 45) <= et_t <= time(15, 55)):
            continue
        c, v = float(row["close"]), float(row["vwap"])
        hi, lo = float(row["high"]), float(row["low"])
        if pos:
            hit = (lo <= pos["stop"]) if pos["side"] == "long" else (hi >= pos["stop"])
            exited = (c < v) if pos["side"] == "long" else (c > v)
            if hit or exited:
                px = pos["stop"] if hit else c
                legs.append({**pos, "exit_t": ts, "exit_px": px,
                             "why": "stop" if hit else "vwap_cross"})
                pos = None
        if not pos:
            if c < v and row["high"] < v * 1.001:  # accepted below VWAP
                pos = {"side": "short", "entry_t": ts, "entry_px": c,
                       "stop": round(c + stop_dist, 2)}
            elif c > v and row["low"] > v * 0.999:
                pos = {"side": "long", "entry_t": ts, "entry_px": c,
                       "stop": round(c - stop_dist, 2)}
    # mark to EOD
    if pos:
        last = day.iloc[-1]["close"]
        legs.append({**pos, "exit_t": day.index[-1], "exit_px": float(last), "why": "eod"})
    return legs, rng


def main():
    print(f"{'SYM':5s} {'range%':>7s} {'legs':>4s} {'sumR':>6s} {'captured$':>10s} {'detail'}")
    total_cap = 0.0
    for s in SYMS:
        df = load(s)
        if df.empty:
            continue
        enr = enrich(df)
        d0 = float(enr.iloc[0]["open"])
        legs, rng = vwap_follower(enr)
        cap = 0.0
        sum_r = 0.0
        detail = []
        for lg in legs:
            sgn = 1 if lg["side"] == "long" else -1
            pnl_sh = (lg["exit_px"] - lg["entry_px"]) * sgn
            r = pnl_sh / max(lg["entry_px"] - lg["stop"], 1e-9) * (1 if lg["side"] == "long"
                                                                   else -1) if False else pnl_sh / (rng * 0.25)
            sum_r += r
            qty = int(EQUITY * RISK_PCT / 100.0 / (rng * 0.25))
            cap += pnl_sh * qty
            t0 = lg["entry_t"].astimezone(ET).strftime("%H:%M")
            t1 = lg["exit_t"].astimezone(ET).strftime("%H:%M")
            detail.append(f"{lg['side'][:1].upper()} {t0}-{t1} {pnl_sh/rng*100:+.1f}%rng {lg['why']}")
        total_cap += cap
        print(f"{s:5s} {rng/d0*100:6.1f}% {len(legs):4d} {sum_r:6.2f} {cap:+10.0f} {'; '.join(detail[:4])}")
    print(f"\nTOTAL capturable by plain VWAP follower @1% risk sizing: ${total_cap:+,.0f}")


if __name__ == "__main__":
    main()
