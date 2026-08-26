"""A/B replay for Aug-25: OLD (pre-change behavior) vs NEW (loss-cluster guards).

Usage: .venv\\Scripts\\python.exe scratch/run_bt_aug25.py [OLD|NEW|BOTH]
Both variants replay the SAME 1-min bars through the exact live TradingEngine;
only the guard params differ.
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
DAY_STR = sys.argv[2] if len(sys.argv) > 2 else "2026-08-25"
TAG_SUFFIX = "_" + DAY_STR.replace("-", "")

# Static watchlist at Aug-25 boot (log) + every symbol actually traded that day.
STATIC_POOL = [
    "AAOI", "AAPL", "AMD", "AMZN", "CRWD", "META", "MSFT", "MU", "NBIS",
    "NVDA", "QQQ", "SKHY", "SNDK", "SPY", "TSLA",
]
AUG25_MOVERS = ["BMNR", "RXRX", "XPEV", "MAIR", "TENX", "GEMI", "IMTX",
                "PRME", "ARCT", "CLYM", "DKS"]


def _symbols_for_day(day: str) -> list[str]:
    """Aug-25 uses its full traded universe; regression days replay the
    static pool plus whatever the live bot actually traded that day."""
    if day == "2026-08-25":
        return STATIC_POOL + AUG25_MOVERS
    import sqlite3
    con = sqlite3.connect(str(ROOT / "data" / "alphadesk.db"))
    rows = con.execute(
        "SELECT DISTINCT symbol FROM trades WHERE exit_at LIKE ?", (day + "%",)
    ).fetchall()
    con.close()
    extra = sorted({r[0] for r in rows} - set(STATIC_POOL))
    return STATIC_POOL + extra


def _starting_cash_for_day(day: str) -> float:
    import sqlite3
    con = sqlite3.connect(str(ROOT / "data" / "alphadesk.db"))
    row = con.execute(
        "SELECT equity FROM equity_snapshots WHERE ts LIKE ? ORDER BY ts LIMIT 1",
        (day + "%",),
    ).fetchone()
    con.close()
    return float(row[0]) if row else 100_000.0


SYMBOLS = _symbols_for_day(DAY_STR)
STARTING_CASH = _starting_cash_for_day(DAY_STR)

# Live Betadesk config during the Aug-25 session (risk log 21:14 IST).
RISK_OLD = {
    "entry_order_type": "market", "risk_per_trade_pct": 1.0, "max_position_pct": 25.0,
    "max_open_positions": 10, "max_daily_loss_pct": 25.0, "max_drawdown_pct": 20.0,
    "consecutive_loss_limit": 5, "cooldown_minutes": 1, "symbol_cooldown_minutes": 1,
    "symbol_cooldown_escalation": False, "strategy_consecutive_loss_limit": 3,
    "strategy_cooldown_minutes": 1, "max_daily_trades": 50,
    "no_entry_minutes_before_close": 30, "flatten_minutes_before_close": 5,
    "entry_block_windows": "", "min_price": 5.0, "min_avg_dollar_volume": 1000000.0,
    "min_stop_pct": 0.0, "ml_confidence_threshold": 0.52,
}

STRATS_OLD = {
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

# Guards validated by this study (all default-OFF in code; enabled here):
GUARDS_RISK = {"max_stop_atr_mult": 6.0}
GUARDS_ORB = {"max_ext_vwap_atr_long": 2.0}
GUARDS_GNG = {"max_dist_high_atr": 3.0}

VARIANT = os.environ.get("VARIANT", "FULL").upper()


def apply_guards(risk: dict, strategies: dict) -> None:
    """Which guards to enable for the NEW variant."""
    if VARIANT == "DEFAULTS":  # no overrides -- exercise shipped code defaults
        return
    if VARIANT == "RISKONLY":  # only the risk-level stop-width ceiling
        k = float(os.environ.get("STOP_ATR_K", "3.0"))
        risk.update({"max_stop_atr_mult": k})
        return
    if VARIANT == "EXT":  # strategy location guards with configurable orb cap
        k = float(os.environ.get("ORB_EXT_K", "3.0"))
        risk.update(GUARDS_RISK)
        strategies["orb"]["params"].update({"max_ext_vwap_atr_long": k})
        strategies["gap_and_go"]["params"].update(GUARDS_GNG)
        return
    risk.update(GUARDS_RISK)
    strategies["orb"]["params"].update(GUARDS_ORB)
    strategies["gap_and_go"]["params"].update(GUARDS_GNG)

# Symbols the LIVE full-universe scanner discovered on Aug-25 and fed to the
# risk manager's size-filter exemption ([Scanner] Live movers log lines).
# The backtest scanner can't reproduce full-universe discovery, so mirror the
# live exemption here -- otherwise penny/sub-$5 movers can never enter.
LIVE_MOVERS_EXEMPT = {"BMNR", "RXRX", "XPEV", "MAIR", "TENX", "GEMI", "IMTX",
                      "PRME", "ARCT", "CLYM", "DKS"}
PINNED = sorted(LIVE_MOVERS_EXEMPT)


def install_mover_sync() -> None:
    """Mirror live discovery inside replays.

    Live, the full-universe scanner discovers movers and (a) exempts them from
    size floors, (b) keeps them on the watchlist across refreshes. The backtest
    scanner only sees CANDIDATE_POOL (no snapshots), so it would evict every
    mover at the first refresh. Patch both effects here -- identically for the
    OLD and NEW variants, so the A/B comparison stays fair.
    """
    import logging

    logging.basicConfig(
        level=logging.INFO if os.environ.get("DEBUG_TRACE") == "2" else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    from app.core.engine import TradingEngine
    from app.core.scanner import MarketScanner
    from app.risk.manager import RiskManager

    def _pd_notna(v):
        try:
            import pandas as pd
            return pd.notna(v)
        except Exception:
            return v is not None

    pd_notna = _pd_notna

    orig_eval = RiskManager.evaluate_entry

    def with_sync(self, signal, ctx, bars, now=None):
        sym = signal.symbol.upper()
        if sym in LIVE_MOVERS_EXEMPT:
            self.live_mover_symbols = set(self.live_mover_symbols) | {sym}
        d = orig_eval(self, signal, ctx, bars, now=now)
        if os.environ.get("DEBUG_TRACE") == "1":
            print(f"[RISK] {signal.symbol} {signal.strategy} approved={d.approved} {d.reason} "
                  f"| k={getattr(self.config, 'max_stop_atr_mult', 'MISSING')} "
                  f"atr={float(bars['atr14'].iloc[-1]) if 'atr14' in bars.columns and pd_notna(bars['atr14'].iloc[-1]) else None}",
                  flush=True)
        return d

    RiskManager.evaluate_entry = with_sync

    orig_refresh = TradingEngine._refresh_watchlist

    async def pinned_refresh(self, now):
        await orig_refresh(self, now)
        merged = list(dict.fromkeys([s.upper() for s in self.watchlist] + PINNED))
        if merged != list(self.watchlist):
            self.watchlist = merged

    TradingEngine._refresh_watchlist = pinned_refresh

    if os.environ.get("DEBUG_TRACE") == "1":
        from app.strategies.pipeline import SignalPipeline

        orig_process = SignalPipeline.process

        def traced_process(self, symbol, df, entries, regime):
            accepted, rejected = orig_process(self, symbol, df, list(entries), regime)
            if entries:
                print(f"[PIPE] {symbol} acc={[s.strategy for s in accepted]} "
                      f"rej={[(s.strategy, r) for s, r in rejected]}", flush=True)
            return accepted, rejected

        SignalPipeline.process = traced_process


def setup_env() -> None:
    for k in ["BOT_BANK_1R", "BOT_RELOCK_MIN", "BOT_REGIME_SLOPE"]:
        os.environ.pop(k, None)
    os.environ["BOT_RUNNER_LADDER"] = "1"


async def run_variant(tag: str, guards: bool) -> dict:
    from app.ai.model import SignalModel
    from app.backtest.engine import BacktestParams, run_backtest
    from app.config import DATA_DIR, MODELS_DIR, RiskConfig, Settings
    from app.data.manager import DataManager, make_provider

    settings = Settings(mode="paper", enable_live_trading=False)
    provider = make_provider(settings.resolve_data_provider("paper"), settings)
    data = DataManager(provider, DATA_DIR / "bars_cache.db")
    model = SignalModel(MODELS_DIR)

    risk = dict(RISK_OLD)
    strategies = json.loads(json.dumps(STRATS_OLD))
    if guards:
        apply_guards(risk, strategies)

    params = BacktestParams(
        symbols=SYMBOLS,
        core_watchlist=[s for s in SYMBOLS[:15]],
        start=datetime.fromisoformat(f"{DAY_STR}T09:30:00-04:00"),
        end=datetime.fromisoformat(f"{DAY_STR}T16:00:00-04:00"),
        starting_cash=STARTING_CASH,
        slippage_bps=2.0,
        use_ml_gate=True,
        disable_scanner=False,
        risk=RiskConfig(**risk),
        strategies=strategies,
    )
    t0 = time.time()
    result = await run_backtest(data, model, params)

    out_csv = ROOT / "scratch" / f"aug25_{tag}{TAG_SUFFIX}_trades.csv"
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
    for t in sorted(result.trades, key=lambda x: x.exit_at):
        et = t.exit_at.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York"))
        print(f"   {et:%H:%M} {t.symbol:5s} {t.strategy:16s} {t.side:5s} x{int(t.qty):5d} "
              f"{t.entry_price:9.2f}->{t.exit_price:9.2f}  {t.pnl:+9.2f}  {t.exit_reason}")
    return {"tag": tag, "n": len(result.trades), "pnl": pnl,
            "metrics": m, "csv": str(out_csv),
            "trades": [(t.symbol, t.strategy, t.pnl) for t in sorted(result.trades, key=lambda x: x.entry_at)]}


async def main():
    outs = []
    setup_env()
    install_mover_sync()
    if WHICH in ("OLD", "BOTH"):
        outs.append(await run_variant("OLD", guards=False))
    if WHICH in ("NEW", "BOTH"):
        outs.append(await run_variant("NEW", guards=True))
    print(f"\n==== SUMMARY {DAY_STR} ====")
    for o in outs:
        print(f"{o['tag']}: {o['n']} trades, ${o['pnl']:,.2f} -> {o['csv']}")


asyncio.run(main())
