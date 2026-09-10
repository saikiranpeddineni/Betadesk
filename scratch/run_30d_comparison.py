import asyncio
import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.ai.model import SignalModel
from app.backtest.engine import BacktestParams, run_backtest
from app.config import MODELS_DIR, DATA_DIR, RiskConfig, Settings
from app.data.manager import DataManager, make_provider

SYMBOLS = [
    "AAOI", "AAPL", "AMD", "CRWD", "META", "MSFT", "MU", "NBIS", "NVDA", "QQQ", "SKHY", "SPY", "TSLA",
    "AMZN", "GOOGL", "AVXL", "ANF", "SMCI", "NOW", "SOFI", "HOOD", "MARA", "MSTR", "DKS", "PCG", "PYPL"
]

RISK_BASE = {
    "entry_order_type": "market",
    "risk_per_trade_pct": 1.0,
    "max_position_pct": 25.0,
    "max_open_positions": 4,
    "max_daily_loss_pct": 3.0,
    "max_drawdown_pct": 20.0,
    "consecutive_loss_limit": 5,
    "cooldown_minutes": 1,
    "symbol_cooldown_minutes": 1,
    "symbol_cooldown_escalation": True,
    "strategy_consecutive_loss_limit": 3,
    "strategy_cooldown_minutes": 1,
    "max_daily_trades": 50,
    "no_entry_minutes_before_close": 30,
    "flatten_minutes_before_close": 5,
    "entry_block_windows": "",
    "min_price": 2.0,
    "min_avg_dollar_volume": 1000000.0,
    "min_stop_pct": 0.0,
    "ml_confidence_threshold": 0.52,
}

START_DATE = datetime.fromisoformat("2026-07-21T09:30:00-04:00")
END_DATE = datetime.fromisoformat("2026-08-31T16:00:00-04:00")

async def execute_run(tag: str, env_vars: dict, risk_overrides: dict, strategy_overrides: dict):
    print(f"\n{'='*80}")
    print(f"STARTING EXACT REPLAY RUN: {tag}")
    print(f"Date Range: {START_DATE} to {END_DATE} (30 Trading Sessions)")
    print(f"Env Configuration: {env_vars}")
    print(f"Risk Configuration Overrides: {risk_overrides}")
    print(f"Strategy Configuration Overrides: {strategy_overrides}")
    print(f"{'='*80}")

    for k, v in env_vars.items():
        os.environ[k] = v

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")
    model = SignalModel(MODELS_DIR)

    risk_cfg = RiskConfig(**{**RISK_BASE, **risk_overrides})

    params = BacktestParams(
        symbols=SYMBOLS,
        start=START_DATE,
        end=END_DATE,
        starting_cash=100_000.0,
        slippage_bps=2.0,
        use_ml_gate=True,
        disable_scanner=False,
        risk=risk_cfg,
        strategies=strategy_overrides if strategy_overrides else None,
    )

    t0 = time.time()
    last = [0]

    def prog(p):
        pct = int(p * 100)
        if pct >= last[0] + 10:
            last[0] = pct
            print(f"  [{tag} Progress] {pct}% ({time.time() - t0:.1f}s)", flush=True)

    result = await run_backtest(data, model, params, on_progress=prog)
    m = result.metrics

    # Save trades
    out_trades = ROOT / "scratch" / f"bt_30d_{tag}_trades.csv"
    with open(out_trades, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "exit_at", "symbol", "strategy", "side", "qty", "entry_price", "exit_price",
            "pnl", "pnl_pct", "r_multiple", "exit_reason"
        ])
        for t in result.trades:
            pnl_pct = ((t.exit_price - t.entry_price) / t.entry_price * 100) if (t.side.value == "buy" if hasattr(t.side, 'value') else t.side == "buy") else ((t.entry_price - t.exit_price) / t.entry_price * 100)
            w.writerow([
                t.exit_at.isoformat(), t.symbol, t.strategy,
                t.side.value if hasattr(t.side, 'value') else t.side,
                t.qty, t.entry_price, t.exit_price,
                round(t.pnl, 2), round(pnl_pct, 2), t.r_multiple, t.exit_reason
            ])

    # Save metrics
    out_metrics = ROOT / "scratch" / f"bt_30d_{tag}_metrics.json"
    with open(out_metrics, "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2, default=str)

    pnl_dollar = m.get("final_equity", 0) - m.get("starting_equity", 0)
    print(f"[{tag} COMPLETE ({time.time() - t0:.1f}s)]")
    print(f"  Net PnL: ${pnl_dollar:,.2f} ({m.get('total_return_pct')}%) | Trades: {m.get('total_trades')} | Win Rate: {m.get('win_rate')}% | Max DD: {m.get('max_drawdown_pct')}% | Profit Factor: {m.get('profit_factor')}")
    return result

async def main():
    # 1. RUN BASELINE
    env_base = {
        "BOT_BANK_1R": "1",
        "BOT_RUNNER_LADDER": "1",
        "BOT_LADDER_ARM_R": "2.0",
        "BOT_LADDER_BUFFER_R": "1.0",
        "BOT_EXTRA_POOL": "1",
    }
    risk_base_overrides = {
        "min_stop_range_pct": 0.0,
    }
    strat_base_overrides = {}
    res_base = await execute_run("BASELINE", env_base, risk_base_overrides, strat_base_overrides)

    # 2. RUN PROPOSED CHANGES
    env_prop = {
        "BOT_BANK_1R": "0",  # Eliminate premature 1R cannibalization
        "BOT_RUNNER_LADDER": "1",
        "BOT_LADDER_ARM_R": "2.0",
        "BOT_LADDER_BUFFER_R": "1.0",
        "BOT_EXTRA_POOL": "1",
    }
    risk_prop_overrides = {
        "min_stop_range_pct": 25.0,  # Floor stop distance at 25% of session range to prevent noise stop-outs
    }
    strat_prop_overrides = {
        "orb": {"params": {"max_ext_vwap_atr": 1.0}},
        "gap_and_go": {"params": {"max_ext_vwap_atr": 1.0}},
    }
    res_prop = await execute_run("PROPOSED", env_prop, risk_prop_overrides, strat_prop_overrides)

    print("\n" + "="*90)
    print("      30-SESSION EXACT PROD REPLAY RUN COMPARISON (2026-07-21 to 2026-08-31)")
    print("="*90)

if __name__ == "__main__":
    asyncio.run(main())
