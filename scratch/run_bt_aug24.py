"""A/B replay: BASELINE (pre-fix behavior) vs FIXED (all repairs).

Usage: .venv\\Scripts\\python.exe scratch/run_bt_aug24.py [BASE|FIX|BOTH] [YYYY-MM-DD]
"""
import asyncio
import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

WHICH = (sys.argv[1] if len(sys.argv) > 1 else "BOTH").upper()
DAY_STR = sys.argv[2] if len(sys.argv) > 2 else "2026-08-24"
TAG_SUFFIX = "_" + DAY_STR.replace("-", "")
SYMBOLS = ["AAOI", "AAPL", "AMD", "AMZN", "CRWD", "LUNR", "META", "MSFT",
           "MU", "NBIS", "NVDA", "QQQ", "SKHY", "SNDK", "SPY", "TSLA"]

# Final LIVE config from the Aug-24 session (handoff doc): ml 0.52, 1-min cooldowns.
RISK_BASE = {
    "entry_order_type": "market", "risk_per_trade_pct": 1.0, "max_position_pct": 25.0,
    "max_open_positions": 4, "max_daily_loss_pct": 3.0, "max_drawdown_pct": 20.0,
    "consecutive_loss_limit": 5, "cooldown_minutes": 1, "symbol_cooldown_minutes": 1,
    "symbol_cooldown_escalation": True, "strategy_consecutive_loss_limit": 3,
    "strategy_cooldown_minutes": 1, "max_daily_trades": 50,
    "no_entry_minutes_before_close": 30, "flatten_minutes_before_close": 5,
    "entry_block_windows": "", "min_price": 5.0, "min_avg_dollar_volume": 1000000.0,
    "min_stop_pct": 0.0, "ml_confidence_threshold": 0.52,
}

STRATS_BASE = {
    "momentum": {"enabled": True, "params": {"reward_risk": 3.0, "vol_z_min": 1.5}},
    "trend_pullback": {"enabled": True, "params": {}},
    "rsi2_reversion": {"enabled": True, "params": {"rsi2_entry": 10.0, "atr_stop_mult": 2.0, "reward_risk": 1.5}},
    "vwap_reversion": {"enabled": True, "params": {}},
    "bb_squeeze": {"enabled": True, "params": {}},
    "orb": {"enabled": True, "params": {}},
    "gap_and_go": {"enabled": True, "params": {}},
    "relative_strength": {"enabled": True, "params": {}},
    "news_breakout": {"enabled": True, "params": {}},
}


def setup_env(variant: str) -> None:
    for k in ["BOT_BANK_1R", "BOT_RELOCK_MIN", "BOT_REGIME_SLOPE", "BOT_RUNNER_LADDER"]:
        os.environ.pop(k, None)
    os.environ["BOT_RUNNER_LADDER"] = "1"  # production default since Aug 23
    if variant in ("FIX", "FIXNC"):
        os.environ["BOT_BANK_1R"] = "1"
        os.environ["BOT_RELOCK_MIN"] = "20"
        os.environ["BOT_REGIME_SLOPE"] = "1"


async def run_variant(tag: str, variant: str) -> dict:
    from app.ai.model import SignalModel
    from app.backtest.engine import BacktestParams, run_backtest
    from app.config import DATA_DIR, MODELS_DIR, RiskConfig, Settings
    from app.data.manager import DataManager, make_provider

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")
    model = SignalModel(MODELS_DIR)

    risk = dict(RISK_BASE)
    strategies = json.loads(json.dumps(STRATS_BASE))
    if variant == "BASE":
        # pre-fix behavior: anti-chase disabled
        strategies["orb"]["params"]["max_ext_vwap_atr"] = 0.0
        strategies["gap_and_go"]["params"]["max_ext_vwap_atr"] = 0.0
    else:  # FIX / FIXNC: stop floor + env flags (set below)
        risk["min_stop_range_pct"] = 25.0  # stop floor: 25% of session range
        os.environ["BOT_BANK_1R"] = "1"
        os.environ["BOT_RELOCK_MIN"] = "20"
        os.environ["BOT_REGIME_SLOPE"] = "1"
    if variant == "FIXNC":  # isolates anti-chase impact
        strategies["orb"]["params"]["max_ext_vwap_atr"] = 0.0
        strategies["gap_and_go"]["params"]["max_ext_vwap_atr"] = 0.0

    params = BacktestParams(
        symbols=SYMBOLS,
        core_watchlist=SYMBOLS,
        start=datetime.fromisoformat(f"{DAY_STR}T09:30:00-04:00"),
        end=datetime.fromisoformat(f"{DAY_STR}T16:00:00-04:00"),
        starting_cash=98_125.14,  # actual session start equity
        slippage_bps=2.0,
        use_ml_gate=True,
        disable_scanner=False,
        risk=RiskConfig(**risk),
        strategies=strategies,
    )
    t0 = time.time()
    result = await run_backtest(data, model, params)

    out_csv = ROOT / "scratch" / f"aug24_{tag}{TAG_SUFFIX}_trades.csv"
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["exit_at", "symbol", "strategy", "side", "qty", "entry_price",
                    "exit_price", "pnl", "r_multiple", "exit_reason"])
        for t in sorted(result.trades, key=lambda x: x.exit_at):
            w.writerow([t.exit_at.isoformat(), t.symbol, t.strategy, t.side, t.qty,
                        round(t.entry_price, 4), round(t.exit_price, 4),
                        round(t.pnl, 2), t.r_multiple, t.exit_reason])

    m = result.metrics
    pnl = sum(t.pnl for t in result.trades)
    print(f"\n[{tag}] trades={len(result.trades)} pnl=${pnl:,.2f} "
          f"wins={sum(1 for t in result.trades if t.pnl > 0)} "
          f"final_eq={m.get('final_equity'):,.2f} maxDD={m.get('max_drawdown_pct')}% "
          f"({time.time() - t0:.0f}s)")
    print("  per trade:")
    for t in sorted(result.trades, key=lambda x: x.exit_at):
        print(f"   {t.exit_at.astimezone(__import__('zoneinfo').ZoneInfo('America/New_York')):%H:%M} "
              f"{t.symbol:5s} {t.strategy:16s} {t.side:5s} x{int(t.qty):5d} "
              f"{t.entry_price:9.2f}->{t.exit_price:9.2f}  {t.pnl:+9.2f}  {t.exit_reason}")
    return {"tag": tag, "n": len(result.trades), "pnl": pnl,
            "metrics": m, "csv": str(out_csv)}


async def main():
    outs = []
    if WHICH in ("BASE", "BOTH"):
        setup_env("BASE")
        outs.append(await run_variant("BASE", "BASE"))
    if WHICH in ("FIX", "FIXNC", "BOTH"):
        setup_env(WHICH)
        outs.append(await run_variant("FIX" if WHICH == "BOTH" else WHICH, WHICH))
    print(f"\n==== SUMMARY {DAY_STR} ====")
    for o in outs:
        print(f"{o['tag']}: {o['n']} trades, ${o['pnl']:,.2f} -> {o['csv']}")


asyncio.run(main())
