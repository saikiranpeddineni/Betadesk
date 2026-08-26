"""Debug probe: why did the Aug-25 OLD replay produce 0 trades?"""
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")

SYMS = ["BMNR", "RXRX"]


async def main():
    from app.ai.model import SignalModel
    from app.backtest.engine import BacktestParams, run_backtest
    from app.config import DATA_DIR, MODELS_DIR, RiskConfig, Settings
    from app.data.manager import DataManager, make_provider

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")
    model = SignalModel(MODELS_DIR)

    risk = {
        "entry_order_type": "market", "risk_per_trade_pct": 1.0, "max_position_pct": 25.0,
        "max_open_positions": 10, "max_daily_loss_pct": 25.0, "max_drawdown_pct": 20.0,
        "consecutive_loss_limit": 5, "cooldown_minutes": 1, "symbol_cooldown_minutes": 1,
        "strategy_consecutive_loss_limit": 3, "strategy_cooldown_minutes": 1,
        "max_daily_trades": 50, "no_entry_minutes_before_close": 30,
        "flatten_minutes_before_close": 5, "ml_confidence_threshold": 0.52,
    }
    strategies = {"orb": {"enabled": True, "params": {}}, "momentum": {"enabled": True, "params": {}}}

    params = BacktestParams(
        symbols=SYMS, core_watchlist=["SPY"],
        start=datetime.fromisoformat("2026-08-25T09:30:00-04:00"),
        end=datetime.fromisoformat("2026-08-25T11:00:00-04:00"),
        starting_cash=97_410.03, slippage_bps=2.0,
        use_ml_gate=True, disable_scanner=True,
        risk=RiskConfig(**risk), strategies=strategies,
    )
    result = await run_backtest(data, model, params)
    print("\nTRADES:", len(result.trades))
    for t in result.trades:
        print(t.symbol, t.strategy, t.pnl, t.exit_reason)
    print("WARNINGS:", result.warnings)


asyncio.run(main())
