"""Fetch Aug 20-25 1Min bars for symbols with thin cache history (warmup needs
prior-day bars). Writes SECONDS epochs (BarCache convention).
"""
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

SYMS = ["AAOI", "AMZN", "CRWD", "META", "MSFT", "NBIS", "QQQ", "SKHY", "SNDK",
        "SPY", "TSLA", "AAPL", "AMD", "MU", "NVDA", "LUNR"]
START = datetime(2026, 8, 19, 0, 0, tzinfo=UTC)
END = datetime(2026, 8, 24, 20, 5, tzinfo=UTC)


async def main():
    p = AlpacaDataProvider(os.environ["ALPACA_API_KEY"], os.environ["ALPACA_API_SECRET"])
    con = sqlite3.connect(r"data/bars_cache.db")
    n_total = 0
    # batch in chunks to stay under request size limits
    for i in range(0, len(SYMS), 6):
        chunk = SYMS[i:i + 6]
        out = await p.get_bars_multi(chunk, "1Min", START, END)
        for sym, df in out.items():
            if df is None or df.empty:
                print(f"{sym}: NO BARS")
                continue
            n = 0
            for ts, row in df.iterrows():
                ts_s = int(ts.timestamp())
                con.execute(
                    "INSERT OR REPLACE INTO bars VALUES ('alpaca', ?, '1Min', ?, ?, ?, ?, ?, ?)",
                    (sym, ts_s, float(row["open"]), float(row["high"]), float(row["low"]),
                     float(row["close"]), float(row["volume"])),
                )
                n += 1
            con.commit()
            print(f"{sym}: +{n} bars (Aug19-24)")
            n_total += n
        await asyncio.sleep(1)
    print(f"TOTAL {n_total}")
    con.close()


asyncio.run(main())
