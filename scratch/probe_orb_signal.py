"""Probe: why no ORB signal for BMNR/RXRX at open on Aug-25 replay?"""
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

ET = ZoneInfo("America/New_York")


async def main():
    from app.ai.features import compute_features
    from app.config import DATA_DIR, Settings
    from app.core.domain import Regime
    from app.data.manager import DataManager, make_provider
    from app.strategies.base import StrategyContext
    from app.strategies.events import EventType, detect_event_and_facts
    from app.strategies.orb import OpeningRangeBreakout

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")

    start = datetime.fromisoformat("2026-08-20T00:00:00+00:00")
    end = datetime.fromisoformat("2026-08-25T20:00:00+00:00")

    for sym in ("BMNR", "RXRX"):
        raw = await data.history(sym, "1Min", start, end)
        print(f"\n=== {sym}: {len(raw)} bars {raw.index[0]} .. {raw.index[-1]}")
        df = compute_features(raw)
        orb = OpeningRangeBreakout()
        day = df[df.index.tz_convert(ET).date == datetime(2026, 8, 25).date()]
        print(f"today bars: {len(day)}")
        for ts, row in day.iterrows():
            t = ts.astimezone(ET)
            if not (t.hour == 9 and 30 <= t.minute <= 45):
                continue
            df_up = df[df.index <= ts]
            et_dates = df_up.index.tz_convert(ET).date
            today = et_dates[-1]
            last = df_up.iloc[-1]
            event_type, facts = detect_event_and_facts(sym, df_up, rs_score=None)
            ctx = StrategyContext(
                position=None, equity=97410.03, regime=Regime.TREND_UP,
                now=ts.to_pydatetime() + __import__("datetime").timedelta(minutes=1),
                daily_sma20=float(last.get("close")) * 0.99,
            )
            ctx.event_type = event_type
            ctx.facts = facts
            sig = orb.on_bar(ctx, sym, df_up)
            print(f"{t:%H:%M} ev={event_type.name if event_type else '-':10s} "
                  f"acc={getattr(facts,'is_accepted','-')} dORB={getattr(facts,'distance_from_orb_pct',None)} "
                  f"volz={getattr(facts,'volume_z',None):.2f}" if facts and getattr(facts, 'volume_z', None) is not None else
                  f"{t:%H:%M} ev={event_type.name if event_type else '-'}")
            if sig:
                print("   SIGNAL:", sig.action, sig.reason[:60])


asyncio.run(main())
