"""Fetch Aug-24 1Min bars for ALL watchlist + scanner-discovered symbols into bars_cache.db."""
import asyncio
import sqlite3
import sys
from datetime import datetime, UTC
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from dotenv import load_dotenv
import os

load_dotenv()

from app.data.alpaca_data import AlpacaDataProvider

SYMS = ["AAOI", "AMZN", "CRWD", "META", "MSFT", "NBIS", "QQQ", "SKHY", "SNDK", "SPY", "LCID", "RKLB", "RGTI"]
START = datetime(2026, 8, 24, 13, 0, tzinfo=UTC)
END = datetime(2026, 8, 24, 20, 5, tzinfo=UTC)


async def main():
    p = AlpacaDataProvider(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_API_SECRET"])
    out = await p.get_bars_multi(SYMS, "1Min", START, END)
    con = sqlite3.connect(r"data/bars_cache.db")
    n_total = 0
    for sym, df in out.items():
        n = 0
        if df is None or df.empty:
            print(f"{sym}: NO BARS")
            continue
        for ts, row in df.iterrows():
            ts_ms = int(ts.timestamp() * 1000) if hasattr(ts, "timestamp") else int(ts)
            con.execute(
                "INSERT OR REPLACE INTO bars VALUES ('alpaca', ?, '1Min', ?, ?, ?, ?, ?, ?)",
                (sym, ts_ms, float(row["open"]), float(row["high"]), float(row["low"]),
                 float(row["close"]), float(row["volume"])),
            )
            n += 1
        con.commit()
        print(f"{sym}: {n} bars cached")
        n_total += n
    print(f"TOTAL {n_total}")
    con.close()


asyncio.run(main())
