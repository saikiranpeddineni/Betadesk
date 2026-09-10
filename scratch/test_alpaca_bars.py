import sys
import asyncio
sys.path.insert(0, "backend")

from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
settings = get_settings()

provider = AlpacaDataProvider(
    api_key=settings.alpaca_api_key,
    api_secret=settings.alpaca_api_secret,
)

async def main():
    start = datetime(2026, 9, 2, 9, 30, tzinfo=ET)
    end = datetime(2026, 9, 2, 16, 0, tzinfo=ET)
    print("Testing AlpacaDataProvider.get_bars for GTLB on 2026-09-02...")
    df = await provider.get_bars("GTLB", "1Min", start=start, end=end)
    print("Success! GTLB bars shape:", df.shape)
    print(df.head(2))
    print(df.tail(2))

asyncio.run(main())
