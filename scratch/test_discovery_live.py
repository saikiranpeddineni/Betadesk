"""Live test: full-universe discovery right now (market is open Aug 25)."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import os
os.environ["BOT_FULL_DISCOVERY"] = "1"

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.config import get_settings
from app.data.manager import DataManager, make_provider
from app.core.scanner import MarketScanner


async def main():
    settings = get_settings()
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, settings.data_dir() / "bars_cache.db" if hasattr(settings, "data_dir") else None or __import__("pathlib").Path("data/bars_cache.db"))
    scanner = MarketScanner(
        data_manager=data,
        core_watchlist=["AAPL", "MU", "NVDA", "TSLA"],
        risk_config=settings.risk_config(),
        use_screener=True,
    )
    import time
    t0 = time.time()
    movers = await scanner._full_discovery_movers()
    dt = time.time() - t0
    print(f"\nDiscovery took {dt:.1f}s -> {len(movers)} movers injected per scan")
    gainers = [m for m in movers if m["direction"] == "gainer"]
    losers = [m for m in movers if m["direction"] == "loser"]
    print(f"{'GAINERS':-^46} {'LOSERS':-^46}")
    for i in range(max(len(gainers), len(losers))):
        g = f"{gainers[i]['symbol']:6s} +{gainers[i]['change_pct']:7.2f}%  ${gainers[i]['price']:<9.3f}" if i < len(gainers) else ""
        l = f"{losers[i]['symbol']:6s} {losers[i]['change_pct']:8.2f}%  ${losers[i]['price']:<9.3f}" if i < len(losers) else ""
        print(f"{g:46s} {l}")
    # show which of yesterday's stars are found today too
    yday = {"DAIC", "GIPR", "XPON", "LUCY", "FLZH", "TRUG", "SDST"}
    found = {m["symbol"] for m in movers} & yday
    print(f"\nyesterday's movers still active today & discovered: {sorted(found)}")


asyncio.run(main())
