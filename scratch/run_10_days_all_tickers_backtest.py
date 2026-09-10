import asyncio
import os
import sys
import json
import time
from datetime import datetime, UTC
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.ai.model import SignalModel
from app.backtest.engine import BacktestParams, run_backtest
from app.config import RiskConfig, get_settings
from app.data.manager import DataManager, make_provider

ET = ZoneInfo("America/New_York")

# Target exactly the last 10 trading sessions
START_DT = datetime(2026, 8, 24, 9, 30, 0, tzinfo=ET)
END_DT = datetime(2026, 9, 9, 16, 0, 0, tzinfo=ET)

# All tickers that were traded in trades table in alphadesk.db
import sqlite3
con = sqlite3.connect(str(REPO_ROOT / 'data' / 'alphadesk.db'))
rows = con.cursor().execute("SELECT DISTINCT symbol FROM trades WHERE exit_at IS NOT NULL").fetchall()
TRADE_TICKERS = sorted([r[0].upper() for r in rows if r[0]])
print(f"Targeting all {len(TRADE_TICKERS)} tickers from trades history: {TRADE_TICKERS}")

async def main():
    print("=" * 80)
    print("STARTING 10-DAY PRODUCTION ENGINE BACKTEST ACROSS ALL TRADE TICKERS")
    print(f"Date Range: {START_DT} to {END_DT} (Last 10 Trading Sessions)")
    print(f"Total Tickers: {len(TRADE_TICKERS)}")
    print("Universal Protections: min_price=3.0, risk_per_trade_pct=0.35, max_stop_pct=1.8, entry_block=15:00-16:00")
    print("=" * 80)

    settings = get_settings()
    provider = make_provider("alpaca", settings)
    cache_path = REPO_ROOT / "data" / "bars_cache.db"
    data = DataManager(provider, cache_path)
    # Serve 100% from local cache since all 103 tickers are now fully cached!
    data.offline = True

    model = SignalModel(REPO_ROOT / "data" / "models")

    risk_cfg = RiskConfig(
        risk_per_trade_pct=0.35,
        max_position_pct=25.0,
        max_daily_loss_pct=1.50,
        min_price=3.0,
        max_stop_pct=1.8,
        entry_block_windows="15:00-16:00",
        min_stop_range_pct=25.0,
        symbol_max_daily_losses=2,
        symbol_quarantine_minutes=180,
        midday_liquidity_gate=True,
        midday_min_confidence=0.70,
    )

    strategies_cfg = {
        "bb_squeeze": {"enabled": True},
        "gap_and_go": {"enabled": True},
        "orb": {"enabled": True},
        "news_breakout": {"enabled": True},
        "momentum": {"enabled": True},
        "trend_pullback": {"enabled": True},
        "rsi2_reversion": {"enabled": True},
        "vwap_reversion": {"enabled": True},
        "relative_strength": {"enabled": True},
        "bear_momentum": {"enabled": False},
    }

    params = BacktestParams(
        symbols=TRADE_TICKERS,
        start=START_DT,
        end=END_DT,
        starting_cash=100_000.0,
        slippage_bps=2.0,
        use_ml_gate=True,
        disable_scanner=False,
        strategies=strategies_cfg,
        risk=risk_cfg,
        core_watchlist=TRADE_TICKERS,
    )

    t0 = time.time()
    result = await run_backtest(data, model, params)
    elapsed = time.time() - t0
    print(f"\nBacktest completed in {elapsed:.1f}s. Bars processed: {result.bars_processed:,}")

    # Process trades
    trades = result.trades
    print(f"Total Completed Trades: {len(trades)}")

    trade_records = []
    for t in trades:
        trade_records.append({
            "symbol": t.symbol,
            "strategy": getattr(t, "strategy", "unknown"),
            "side": getattr(t, "side", ""),
            "entry_time": str(t.entry_at),
            "exit_time": str(t.exit_at),
            "date": str(t.exit_at)[:10] if t.exit_at else "unknown",
            "entry_price": getattr(t, "entry_price", 0.0),
            "exit_price": getattr(t, "exit_price", 0.0),
            "qty": getattr(t, "qty", 0),
            "pnl": round(t.pnl, 2),
            "pnl_pct": getattr(t, "pnl_pct", 0.0),
            "r_multiple": getattr(t, "r_multiple", None),
            "exit_reason": getattr(t, "exit_reason", ""),
        })

    df_trades = pd.DataFrame(trade_records)
    
    # Save raw trades to CSV
    csv_path = REPO_ROOT / "scratch" / "backtest_last_10_days_trades.csv"
    df_trades.to_csv(csv_path, index=False)
    print(f"Saved all trade details to {csv_path}")

    # Print Summary Metrics
    m = result.metrics
    print("\n" + "=" * 80)
    print("METRICS SUMMARY:")
    for k, v in m.items():
        if isinstance(v, float):
            print(f"  {k:<25}: {v:,.2f}")
        else:
            print(f"  {k:<25}: {v}")

    # Day-by-day P&L
    if not df_trades.empty:
        print("\n" + "=" * 80)
        print("DAY-BY-DAY P&L:")
        daily = df_trades.groupby("date").agg(
            trades=("symbol", "count"),
            wins=("pnl", lambda s: (s > 0).sum()),
            losses=("pnl", lambda s: (s <= 0).sum()),
            pnl=("pnl", "sum"),
        ).reset_index()
        daily["win_rate"] = (daily["wins"] / daily["trades"] * 100).round(1)
        daily["cum_pnl"] = daily["pnl"].cumsum().round(2)
        print(daily.to_string(index=False))

        # Strategy breakdown
        print("\n" + "=" * 80)
        print("STRATEGY BREAKDOWN:")
        strat = df_trades.groupby("strategy").agg(
            trades=("symbol", "count"),
            wins=("pnl", lambda s: (s > 0).sum()),
            win_rate=("pnl", lambda s: (s > 0).mean() * 100),
            total_pnl=("pnl", "sum"),
            avg_pnl=("pnl", "mean"),
        ).reset_index()
        print(strat.sort_values(by="total_pnl", ascending=False).to_string(index=False))

        # Top 10 winning trades
        print("\n" + "=" * 80)
        print("TOP 10 WINNERS:")
        print(df_trades.sort_values(by="pnl", ascending=False).head(10)[
            ["symbol", "strategy", "entry_price", "exit_price", "pnl", "exit_reason", "date"]
        ].to_string(index=False))

        # Top 5 losing trades
        print("\n" + "=" * 80)
        print("TOP 5 LOSERS:")
        print(df_trades.sort_values(by="pnl", ascending=True).head(5)[
            ["symbol", "strategy", "entry_price", "exit_price", "pnl", "exit_reason", "date"]
        ].to_string(index=False))

if __name__ == "__main__":
    asyncio.run(main())
