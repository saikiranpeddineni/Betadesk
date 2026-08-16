"""Verification script: run a single-day replay on MU for Aug 10 to validate
the 50%% scale-out mechanic introduced by the Native Scale-Out Engine Upgrade.

Expected result:
  - vwap_reversion produces two fills: 50%% exit at VWAP ~864.80,
    then a trailing-stop exit at 875+.
  - Net R-multiple significantly positive (target 5-8R blended).
"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

async def main():
    from app.backtest.engine import BacktestParams, run_backtest
    from app.data.manager import make_provider, DataManager
    from app.config import Settings, DATA_DIR
    from app.core.domain import SignalAction
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ET = ZoneInfo("America/New_York")
    start = datetime(2026, 8, 10, 9, 30, tzinfo=ET)
    end   = datetime(2026, 8, 10, 16, 0,  tzinfo=ET)

    settings = Settings(mode="paper")
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data     = DataManager(provider, DATA_DIR / "bars_cache_test.db")

    params = BacktestParams(
        symbols=["MU"],
        start=start,
        end=end,
        starting_cash=100_000.0,
        use_ml_gate=False,
        strategies={
            "vwap_reversion": {"enabled": True},
            "orb":            {"enabled": False},
        },
    )

    class DummyModel:
        """Minimal mock that satisfies SignalPipeline.model interface."""
        def score_action(self, features, action) -> float:
            return 0.99  # always pass ML gate
        def predict(self, df):
            return 0.99
        def info(self):
            return {"name": "dummy", "trained": False}

    res = await run_backtest(data, DummyModel(), params)

    print("\n========== TRADES ==========")
    for t in res.trades:
        r = f"  R={t.r_multiple:.2f}" if t.r_multiple is not None else ""
        print(
            f"  {t.strategy:<20} {t.side:<5} qty={t.qty:g}  "
            f"entry={t.entry_price:.2f}  exit={t.exit_price:.2f}  "
            f"pnl={t.pnl:+.2f}{r}  reason={t.exit_reason}"
        )

    print(f"\nTotal trades : {len(res.trades)}")
    print(f"Net PnL      : {sum(t.pnl for t in res.trades):+.2f}")
    if res.warnings:
        print("\nWarnings:")
        for w in res.warnings:
            print(f"  ! {w}")

asyncio.run(main())
