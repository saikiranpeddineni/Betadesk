import asyncio
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd

# Add repo root to path
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.ai.model import SignalModel
from app.backtest.engine import BacktestParams, run_backtest
from app.config import RiskConfig, get_settings
from app.data.manager import DataManager, make_provider

ET = ZoneInfo("America/New_York")

# Target 30 trading sessions
START_DT = datetime(2026, 7, 21, 9, 30, 0, tzinfo=ET)
END_DT = datetime(2026, 8, 31, 16, 0, 0, tzinfo=ET)

# Target 48 tickers identified from live trade history and cache
TARGET_TICKERS = [
    'SPY', 'AMD', 'META', 'QQQ', 'SMCI', 'XOM', 'NBIS', 'MSFT', 'AAPL', 'INTC',
    'NVDA', 'AMZN', 'MU', 'SNDK', 'TSLA', 'LUNR', 'BMNR', 'XPEV', 'MAIR', 'RXRX',
    'TENX', 'IMTX', 'GEMI', 'PRME', 'ARCT', 'CLYM', 'DKS', 'SMR', 'IBIT', 'QFIN',
    'SMTC', 'ANF', 'AVXL', 'BHVN', 'CYPH', 'SAIL', 'FWDI', 'PURR', 'FIG', 'HRL',
    'OKTA', 'NOW', 'TQQQ', 'PYPL', 'PCG', 'MARA', 'CRWD', 'CRM'
]

async def main():
    print("=" * 80)
    print("RUNNING EXACT PRODUCTION REPLAY BACKTEST ACROSS LAST 30 SESSIONS")
    print(f"Date Range: {START_DT} to {END_DT} (30 Sessions)")
    print(f"Tickers ({len(TARGET_TICKERS)}): {TARGET_TICKERS}")
    print("=" * 80)

    # Set production environment flags for the runner ladder
    os.environ["BOT_RUNNER_LADDER"] = "1"
    os.environ["BOT_LADDER_ARM_R"] = "2.0"
    os.environ["BOT_LADDER_BUFFER_R"] = "1.0"
    os.environ["BOT_BANK_1R"] = "0"
    os.environ["BOT_EXTRA_POOL"] = "1"

    # Initialize data provider and offline cache manager
    settings = get_settings()
    provider = make_provider("alpaca", settings)
    cache_path = REPO_ROOT / "data" / "bars_cache.db"
    data = DataManager(provider, cache_path)
    data.offline = True  # serve 100% from cache, prevent external API rate-limiting

    # Initialize ML signal model
    model = SignalModel(REPO_ROOT / "data" / "models")

    # Initialize risk config with 25% session range noise stop floor
    risk_cfg = RiskConfig(
        min_stop_range_pct=25.0,
        risk_per_trade_pct=0.5,
        max_position_pct=20.0,
        max_open_positions=4,
        max_daily_loss_pct=3.0,
        max_drawdown_pct=20.0,
        consecutive_loss_limit=5,
        cooldown_minutes=1,
        symbol_cooldown_minutes=1,
        strategy_consecutive_loss_limit=3,
        strategy_cooldown_minutes=1,
        max_daily_trades=50,
        no_entry_minutes_before_close=30,
        flatten_minutes_before_close=5,
    )

    # Strategies configuration with anti-chase guard
    strategies_cfg = {
        "orb": {"params": {"max_ext_vwap_atr": 1.0, "max_ext_vwap_atr_long": 3.0}},
        "gap_and_go": {"params": {"max_ext_vwap_atr": 1.0}},
    }

    params = BacktestParams(
        symbols=TARGET_TICKERS,
        start=START_DT,
        end=END_DT,
        starting_cash=100_000.0,
        slippage_bps=2.0,
        use_ml_gate=True,
        disable_scanner=False,
        risk=risk_cfg,
        strategies=strategies_cfg,
        core_watchlist=TARGET_TICKERS,
    )

    t0 = time.time()
    last_pct = [0]
    def on_progress(p: float):
        pct = int(p * 100)
        if pct >= last_pct[0] + 10:
            last_pct[0] = (pct // 10) * 10
            print(f"  [Replay Progress] {last_pct[0]}% ({time.time() - t0:.1f}s)", flush=True)

    result = await run_backtest(data, model, params, on_progress)

    print("\n" + "=" * 80)
    print("BACKTEST RUN COMPLETED SUCCESSFULLY")
    print("=" * 80)

    # Export trades to CSV using model_dump
    trade_dicts = []
    for t in result.trades:
        d = t.model_dump(mode="json")
        exit_dt = pd.to_datetime(t.exit_at) if t.exit_at else None
        d["session_date"] = exit_dt.tz_convert(ET).strftime("%Y-%m-%d") if exit_dt and exit_dt.tzinfo else (exit_dt.strftime("%Y-%m-%d") if exit_dt else None)
        trade_dicts.append(d)

    df_trades = pd.DataFrame(trade_dicts)
    df_trades.to_csv("scratch/exact_30d_replay_trades.csv", index=False)
    print(f"Saved {len(df_trades)} trade records to scratch/exact_30d_replay_trades.csv")

    # Display key metrics
    print("\n--- PERFORMANCE SUMMARY METRICS ---")
    for k, v in result.metrics.items():
        if isinstance(v, float):
            print(f"  {k}: {v:,.2f}")
        else:
            print(f"  {k}: {v}")

    # Generate session breakdown
    if not df_trades.empty and "session_date" in df_trades.columns:
        print("\n--- SESSION BY SESSION BREAKDOWN ---")
        session_summary = df_trades.groupby("session_date")["pnl"].agg(
            trades="count",
            net_pnl="sum",
            wins=lambda x: (x > 0).sum(),
            losses=lambda x: (x < 0).sum()
        ).reset_index()
        session_summary["win_rate"] = (session_summary["wins"] / session_summary["trades"] * 100).round(1).astype(str) + "%"
        session_summary["net_pnl_str"] = session_summary["net_pnl"].apply(lambda x: f"${x:>+9.2f}")
        print(session_summary[["session_date", "trades", "wins", "losses", "win_rate", "net_pnl_str"]].to_string(index=False))

    # Generate strategy breakdown
    if not df_trades.empty and "strategy" in df_trades.columns:
        print("\n--- STRATEGY PERFORMANCE BREAKDOWN ---")
        strat_summary = df_trades.groupby("strategy")["pnl"].agg(
            trades="count",
            net_pnl="sum",
            wins=lambda x: (x > 0).sum(),
            losses=lambda x: (x < 0).sum()
        ).reset_index()
        strat_summary["win_rate"] = (strat_summary["wins"] / strat_summary["trades"] * 100).round(1).astype(str) + "%"
        strat_summary["net_pnl_str"] = strat_summary["net_pnl"].apply(lambda x: f"${x:>+9.2f}")
        print(strat_summary[["strategy", "trades", "wins", "losses", "win_rate", "net_pnl_str"]].to_string(index=False))

if __name__ == "__main__":
    asyncio.run(main())
