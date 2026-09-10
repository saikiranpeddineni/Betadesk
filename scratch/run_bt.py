"""Run the exact-replay backtest with the 16k-run parameters. Usage:
   .venv\\Scripts\\python.exe scratch/run_bt.py <tag> [extra_env as K=V,K=V]
Saves metrics + trades CSV to scratch/bt_<tag>.*
"""
import asyncio
import csv
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

TAG = sys.argv[1] if len(sys.argv) > 1 else "run"
if len(sys.argv) > 2 and sys.argv[2]:
    for kv in sys.argv[2].split(","):
        k, _, v = kv.partition("=")
        os.environ[k] = v
print(f"[env] BOT_RUNNER_LADDER={os.environ.get('BOT_RUNNER_LADDER', '<unset>')} "
      f"BOT_LADDER_ARM_R={os.environ.get('BOT_LADDER_ARM_R', '<unset>')} "
      f"BOT_EXTRA_POOL={os.environ.get('BOT_EXTRA_POOL', '<unset>')}", flush=True)

# Variant registry: tag -> overrides applied on top of the 16k-run parameters.
# Every knob defaults to its inert value so unlisted tags reproduce BASELINE.
VARIANTS = {
    # anti-chase guard at 1 ATR beyond VWAP on orb + gap_and_go
    "CHASE1": {"strategies": {
        "orb": {"params": {"max_ext_vwap_atr": 1.0}},
        "gap_and_go": {"params": {"max_ext_vwap_atr": 1.0}},
    }},
    # stop distance floored at 25% of the session range
    "STOPF25": {"risk": {"min_stop_range_pct": 25.0}},
    # time stop: flat after 10 min without +0.5R
    "TIME10": {"env": {"BOT_TIME_STOP_MIN": "10", "BOT_PROOF_R": "0.5"}},
    # trail only after +0.5R proof
    "TPROOF": {"env": {"BOT_TRAIL_AFTER_PROOF": "1", "BOT_PROOF_R": "0.5"}},
    # everything together
    "COMBO": {
        "strategies": {
            "orb": {"params": {"max_ext_vwap_atr": 1.0}},
            "gap_and_go": {"params": {"max_ext_vwap_atr": 1.0}},
        },
        "risk": {"min_stop_range_pct": 25.0},
        "env": {"BOT_TIME_STOP_MIN": "10", "BOT_PROOF_R": "0.5",
                "BOT_TRAIL_AFTER_PROOF": "1"},
    },
}
V = VARIANTS.get(TAG, {})
for k, v in (V.get("env") or {}).items():
    os.environ[k] = v

from app.ai.model import SignalModel
from app.backtest.engine import BacktestParams, run_backtest
from app.config import MODELS_DIR, DATA_DIR, RiskConfig, Settings
from app.data.manager import DataManager, make_provider

SYMBOLS = ["AAOI", "AAPL", "AMD", "CRWD", "META", "MSFT", "MU", "NBIS", "NVDA", "QQQ", "SKHY", "SPY", "TSLA"]
RISK = {
    "entry_order_type": "market", "risk_per_trade_pct": 1.0, "max_position_pct": 25.0,
    "max_open_positions": 4, "max_daily_loss_pct": 1.0, "max_drawdown_pct": 20.0,
    "consecutive_loss_limit": 5, "cooldown_minutes": 30, "symbol_cooldown_minutes": 30,
    "symbol_cooldown_escalation": True, "strategy_consecutive_loss_limit": 3,
    "strategy_cooldown_minutes": 30, "max_daily_trades": 50,
    "no_entry_minutes_before_close": 30, "flatten_minutes_before_close": 5,
    "entry_block_windows": "", "min_price": 5.0, "min_avg_dollar_volume": 1000000.0,
    "min_stop_pct": 0.0, "ml_confidence_threshold": 0.62,
}


async def main():
    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")
    model = SignalModel(MODELS_DIR)
    params = BacktestParams(
        symbols=SYMBOLS,
        start=datetime.fromisoformat("2026-06-18T09:30:00-04:00"),
        end=datetime.fromisoformat("2026-08-14T16:00:00-04:00"),
        starting_cash=100_000.0,
        slippage_bps=2.0,
        use_ml_gate=True,
        disable_scanner=False,
        risk=RiskConfig(**{**RISK, **(V.get("risk") or {})}),
        strategies=V.get("strategies"),
    )
    t0 = time.time()
    last = [0]

    def prog(p):
        pct = int(p * 100)
        if pct >= last[0] + 10:
            last[0] = pct
            print(f"[progress] {pct}% ({time.time() - t0:.0f}s)", flush=True)

    result = await run_backtest(data, model, params, on_progress=prog)
    m = result.metrics
    out = ROOT / "scratch" / f"bt_{TAG}_trades.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["exit_at", "symbol", "strategy", "side", "qty", "entry_price", "exit_price",
                    "pnl", "r_multiple", "exit_reason"])
        for t in result.trades:
            w.writerow([t.exit_at.isoformat(), t.symbol, t.strategy, t.side, t.qty,
                        t.entry_price, t.exit_price, round(t.pnl, 2), t.r_multiple, t.exit_reason])
    import json

    (ROOT / "scratch" / f"bt_{TAG}_metrics.json").write_text(json.dumps(m, indent=1))
    pnl_dollar = m.get("final_equity", 0) - m.get("starting_equity", 0)
    print(f"[done {time.time() - t0:.0f}s] return={m.get('total_return_pct')}% "
          f"pnl=${pnl_dollar:,.0f} trades={m.get('total_trades')} "
          f"win={m.get('win_rate')}% maxDD={m.get('max_drawdown_pct')}% PF={m.get('profit_factor')}", flush=True)
    print(f"[saved] {out}", flush=True)


asyncio.run(main())
