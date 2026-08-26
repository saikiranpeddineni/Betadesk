"""Measure VWAP extension (in 1-min ATRs) at specific entries to calibrate guards."""
import sqlite3
import sys
from datetime import datetime, UTC
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import pandas as pd

from app.indicators.ta import enrich

DATA = Path(__file__).resolve().parents[1] / "data"

CASES = [
    # day, sym, utc bar time of entry, side, label
    ("2026-08-24", "AMD", "2026-08-24 13:53", "short", "AMD chase (live loser)"),
    ("2026-08-24", "MU", "2026-08-24 14:03", "short", "MU chase (live loser)"),
    ("2026-08-24", "NVDA", "2026-08-24 14:17", "short", "NVDA chase (live loser)"),
    ("2026-08-21", "TSLA", "2026-08-21 14:01", "long", "TSLA winner #1 (blocked by 1.2 cap)"),
    ("2026-08-21", "TSLA", "2026-08-21 17:00", "long", "TSLA re-entry winner"),
    ("2026-08-20", "SNDK", "2026-08-20 14:57", "long", "SNDK blowoff (FIX -375)"),
]


def load(sym, day):
    con = sqlite3.connect(DATA / "bars_cache.db")
    d0 = int(datetime.fromisoformat(day + "T00:00:00+00:00").timestamp())
    rows = con.execute(
        "SELECT ts,open,high,low,close,volume FROM bars WHERE provider='alpaca' AND symbol=? "
        "AND tf='1Min' AND ts>=? AND ts<? ORDER BY ts", (sym, d0, d0 + 86400)).fetchall()
    con.close()
    idx = pd.DatetimeIndex([datetime.fromtimestamp(r[0], tz=UTC) for r in rows])
    return pd.DataFrame([{"open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in rows], index=idx)


for day, sym, tstr, side, label in CASES:
    df = load(sym, day)
    enr = enrich(df)
    t = datetime.fromisoformat(tstr).replace(tzinfo=UTC)
    sub = enr.loc[:pd.Timestamp(t)]
    last = sub.iloc[-1]
    ext = (last["close"] - last["vwap"]) / last["atr14"]
    print(f"{label:42s} {day} {sym:5s} close={last['close']:9.2f} vwap={last['vwap']:9.2f} "
          f"atr={last['atr14']:7.3f} ext={ext:+6.2f} ATR")
