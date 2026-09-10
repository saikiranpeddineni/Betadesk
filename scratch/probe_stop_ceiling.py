"""Probe: why doesn't max_stop_atr_mult reject ARCT-style wide stops?"""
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
    import pandas as pd
    from app.ai.features import compute_features
    from app.config import DATA_DIR, RiskConfig, Settings
    from app.core.clock import MarketClock
    from app.core.domain import Signal, SignalAction
    from app.risk.manager import AccountContext
    from app.data.manager import DataManager, make_provider
    from app.risk.manager import RiskManager

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")

    raw = await data.history("ARCT", "1Min",
                             datetime.fromisoformat("2026-08-20T00:00:00+00:00"),
                             datetime.fromisoformat("2026-08-25T20:00:00+00:00"))
    df = compute_features(raw)
    cut = df[df.index <= pd.Timestamp("2026-08-25 14:51:00", tz="UTC")].tail(400)
    last = cut.iloc[-1]
    print("atr14:", last["atr14"], "| close:", last["close"])

    cfg = RiskConfig(max_stop_atr_mult=3.0, min_price=5.0)
    rm = RiskManager(cfg, MarketClock(always_open=True))
    rm.live_mover_symbols = {'ARCT'}
    sig = Signal(
        symbol="ARCT", action=SignalAction.ENTER_LONG, confidence=0.8,
        strategy="orb", reason="test", price=float(last["close"]),
        stop_loss=round(float(last["close"]) - 0.64, 4),  # ~7x ATR structural-ish
        omit_take_profit=True,
    )
    ctx = AccountContext(
        equity=97410.03, cash=97410.03, positions=[], day_pnl=0.0,
        session_start_equity=97410.03, peak_equity=97410.03,
        day_trades_today=0, is_paper=True,
    )
    d = rm.evaluate_entry(sig, ctx, cut, now=cut.index[-1].to_pydatetime())
    print("approved:", d.approved, "| reason:", d.reason)


asyncio.run(main())
