import sys
sys.path.insert(0, "backend")
from dotenv import load_dotenv
load_dotenv()

import pandas as pd
from app.data.alpaca_data import AlpacaDataProvider
from app.indicators.ta import enrich

watchlist = ['TENX', 'TTAN', 'ODD', 'MIND', 'TYRA', 'WW', 'XPOF', 'BRZE', 'NBIS', 'INTC', 'MRVL', 'LRCX', 'MSTR', 'MARA', 'ZS', 'NFLX', 'CRM', 'HOOD', 'NOW', 'CRWD', 'AAOI', 'AAPL', 'AEHL', 'ALMS', 'AMD', 'AMZN', 'ASST', 'AVXL', 'CNXC', 'COOT']

import asyncio
from datetime import datetime, timedelta, UTC
from zoneinfo import ZoneInfo
ET = ZoneInfo("America/New_York")

import os
api_key = os.getenv("ALPACA_API_KEY")
api_secret = os.getenv("ALPACA_API_SECRET")

async def main():
    p = AlpacaDataProvider(api_key, api_secret)
    now = datetime.now(UTC)
    start = now - timedelta(days=2)
    print(f"Testing {len(watchlist)} symbols...")
    for sym in watchlist:
        try:
            df = await p.get_bars(sym, "1Min", start, now)
            if df.empty:
                print(f"{sym}: empty")
                continue
            # check dtypes
            dtypes = {col: str(df[col].dtype) for col in df.columns}
            # test enrich
            try:
                edf = enrich(df)
            except Exception as e:
                print(f"FAILED on {sym}: {e} (dtypes: {dtypes})")
        except Exception as e:
            print(f"API failed on {sym}: {e}")
    await p.close()

asyncio.run(main())
