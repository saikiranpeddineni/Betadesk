"""Missed-opportunity replay for 2026-08-24.

Replays every enabled strategy over the FULL paper watchlist (+ scanner names)
using the exact Alpaca 1Min bars, then applies the same ML pipeline gate.
Answers: which watchlist symbols had valid entries, and at which gate they died.
"""
import json
import sqlite3
import sys
from datetime import datetime, UTC, time
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import pandas as pd
import yfinance as yf

from app.ai.features import latest_feature_row
from app.ai.model import SignalModel
from app.ai.regime import detect_regime
from app.core.domain import SignalAction
from app.indicators.ta import enrich
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts
from app.strategies.pipeline import SignalPipeline
from app.strategies import create_strategies

ET = ZoneInfo("America/New_York")
DATA = Path(__file__).resolve().parents[1] / "data"
DAY = datetime(2026, 8, 24, tzinfo=UTC)

SYMS = ["AAOI", "AAPL", "AMD", "AMZN", "CRWD", "META", "MSFT", "MU",
        "NBIS", "NVDA", "QQQ", "SKHY", "SNDK", "SPY", "TSLA", "LUNR"]

ML_THRESHOLD = 0.52          # live value on Aug 24 (handoff doc)
MAX_OPEN_POSITIONS = 4       # risk_config.max_open_positions


def load_bars(sym: str) -> pd.DataFrame:
    con = sqlite3.connect(DATA / "bars_cache.db")
    rows = con.execute(
        "SELECT ts, open, high, low, close, volume FROM bars "
        "WHERE provider='alpaca' AND symbol=? AND tf='1Min' ORDER BY ts", (sym,)
    ).fetchall()
    con.close()
    if not rows:
        return pd.DataFrame()
    idx = pd.DatetimeIndex([datetime.fromtimestamp(r[0] / 1000, tz=UTC) for r in rows])
    return pd.DataFrame(
        [{"open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in rows],
        index=idx,
    )


def daily_context(sym: str) -> tuple[float, list[float]]:
    """(prev_close, prior daily closes) from cached Alpaca 1Day bars.

    1Day rows may be stamped in seconds OR ms depending on writer; normalize.
    The engine treats today's running partial bar as 'today' and the last
    completed bar as prev_close -- mirror that here.
    """
    con = sqlite3.connect(DATA / "bars_cache.db")
    rows = con.execute(
        "SELECT ts, close FROM bars WHERE provider='alpaca' AND symbol=? AND tf='1Day' ORDER BY ts",
        (sym,),
    ).fetchall()
    con.close()
    day_cut = DAY.timestamp() * (1000.0 if rows and rows[-1][0] > 1e11 else 1.0)
    prior = [float(r[1]) for r in rows if r[0] < day_cut]
    if len(prior) < 2:
        raise ValueError(f"no daily history for {sym}")
    return prior[-1], prior


def simulate_exit(df_all: pd.DataFrame, entry_t: datetime, side: str, entry_px: float,
                  stop: float | None, target: float | None):
    """Walk forward to first stop/target touch or EOD flatten. Returns (exit_t, exit_px, reason)."""
    sgn = 1.0 if side == "long" else -1.0
    future = df_all.loc[df_all.index > entry_t]
    eod = datetime(2026, 8, 24, 20, 0, tzinfo=UTC)
    for ts, row in future.iterrows():
        t = ts.to_pydatetime()
        if t >= datetime(2026, 8, 24, 19, 55, tzinfo=UTC):
            return t, float(row["close"]), "eod"
        hi, lo = float(row["high"]), float(row["low"])
        if stop is not None and (lo <= stop if side == "long" else hi >= stop):
            return t, stop, "stop"
        if target is not None and (hi >= target if side == "long" else lo <= target):
            return t, target, "target"
    last = future.iloc[-1]
    return eod, float(last["close"]), "eod"


def main() -> None:
    con = sqlite3.connect(DATA / "alphadesk.db")
    overrides = json.loads(con.execute(
        "SELECT value FROM app_settings WHERE key='paper:strategies'").fetchone()[0])
    con.close()

    model = SignalModel(DATA / "models")
    pipe = SignalPipeline(model, ml_threshold=ML_THRESHOLD)

    prev_close, prior_closes = {}, {}
    for s in SYMS:
        try:
            prev_close[s], prior_closes[s] = daily_context(s)
        except Exception as exc:  # noqa: BLE001
            print(f"daily context failed {s}: {exc}")
            prev_close[s], prior_closes[s] = float("nan"), []
    print("prev_close:", {k: round(v, 2) for k, v in prev_close.items() if v == v})

    def sma20_at(sym: str, price_now: float):
        pc = prior_closes.get(sym) or []
        if len(pc) < 5:
            return None
        tail = pc[-(20 - 1):] + [price_now]
        return sum(tail) / len(tail)

    frames = {s: load_bars(s) for s in SYMS}

    # change_pct vs prev close per symbol per minute (scanner's intraday_pct proxy)
    chg = {}
    for s in SYMS:
        f = frames.get(s)
        if f is None or f.empty:
            chg[s] = pd.Series(dtype=float)
            continue
        day = f[(f.index >= DAY)]
        chg[s] = (day["close"] / prev_close[s] - 1.0) * 100.0

    all_times = sorted({t for s in SYMS for t in frames[s].index
                        if t >= DAY and t.to_pydatetime().astimezone(ET).time() >= time(9, 31)})

    raw_signals = []     # every strategy entry signal pre-gate
    would_trades = []    # post-ML, post-cap simulated trades
    ml_rejects = []

    open_pos = []  # list of dicts with exit_t
    traded = set() # (sym, strategy) once-per-day

    for t in all_times:
        # retire closed positions
        open_pos = [p for p in open_pos if p["exit_t"] > t.to_pydatetime()]
        rs_map = {}
        for s in SYMS:
            c = chg[s].get(t)
            rs_map[s] = c if c is not None else 0.0
        vals = sorted(rs_map.values())
        n = max(len(vals) - 1, 1)
        for s in SYMS:
            rs_score = sum(1 for x in vals if x <= rs_map[s]) / (n + 1)
            if s not in frames or frames[s].empty:
                continue
            window = frames[s].loc[:t].tail(400)
            if len(window) < 60:
                continue
            enr = enrich(window)
            regime, _ = detect_regime(enr)
            event, facts = detect_event_and_facts(s, enr, rs_score=rs_score)
            now_et = t.astimezone(ET).time()
            if not (time(9, 31) <= now_et <= time(15, 55)):
                continue
            mover_pct = float(rs_map[s])
            sctx = StrategyContext(
                position=None, equity=97_000.0, regime=regime,
                now=t.to_pydatetime(), daily_sma20=sma20_at(s, float(enr["close"].iloc[-1])),
                mover_change_pct=mover_pct,
                mover_bias=("gainer" if mover_pct >= 0.5 else "loser" if mover_pct <= -0.5 else None),
                rs_score=rs_score, event_type=event, facts=facts,
            )
            for strat in create_strategies(overrides):
                if not strat.enabled or (s, strat.name) in traded:
                    continue
                try:
                    sig = strat.on_bar(sctx, s, enr)
                except Exception as exc:  # noqa: BLE001
                    print(f"{strat.name} on {s}@{t}: {exc}")
                    continue
                if sig is None or sig.action not in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
                    continue
                side = "long" if sig.action == SignalAction.ENTER_LONG else "short"
                raw_signals.append((t, s, strat.name, side, round(float(sig.price or enr['close'].iloc[-1]), 2),
                                    sig.confidence))
                accepted, rejected = pipe.process(s, enr, [sig], regime)
                if accepted:
                    if len(open_pos) >= MAX_OPEN_POSITIONS:
                        ml_rejects.append((t, s, strat.name, "max_open_positions cap"))
                        continue
                    sig = accepted[0]
                    traded.add((s, strat.name))
                    entry_px = float(sig.price or enr["close"].iloc[-1])
                    exit_t, exit_px, reason = simulate_exit(frames[s], t.to_pydatetime(), side, entry_px,
                                                            sig.stop_loss, getattr(sig, "scale_out_target", None))
                    pnl_r = ((exit_px - entry_px) * (1 if side == "long" else -1)
                             / abs(entry_px - sig.stop_loss) if sig.stop_loss else 0.0)
                    trade = {"t": t, "sym": s, "strat": strat.name, "side": side, "entry": entry_px,
                             "stop": sig.stop_loss, "target": getattr(sig, "scale_out_target", None),
                             "exit_t": exit_t, "exit_px": exit_px, "reason": reason,
                             "r": round(pnl_r, 2), "ml": sig.ml_probability}
                    would_trades.append(trade)
                    open_pos.append(trade)
                else:
                    why = rejected[0][1] if rejected else "?"
                    ml_rejects.append((t, s, strat.name, why))

    print("\n" + "=" * 100)
    print(f"RAW STRATEGY ENTRY SIGNALS (pre-ML): {len(raw_signals)}")
    for t, s, strat, side, px, conf in raw_signals:
        print(f"  {t.astimezone(ET):%H:%M} ET  {s:5s} {strat:16s} {side:5s} @ {px:9.2f} conf={conf}")

    print("\n" + "=" * 100)
    print(f"MISSED-OPPORTUNITY LEDGER (ML gate + 4-slot cap applied; exits=stop/target/EOD): {len(would_trades)} trades")
    tot_r = 0.0
    for tr in sorted(would_trades, key=lambda x: x["t"]):
        tot_r += tr["r"]
        print(f"  {tr['t'].astimezone(ET):%H:%M}-{tr['exit_t'].astimezone(ET):%H:%M} ET {tr['sym']:5s} "
              f"{tr['strat']:16s} {tr['side']:5s} in={tr['entry']:9.2f} out={tr['exit_px']:9.2f} "
              f"({tr['reason']:6s}) R={tr['r']:+.2f} ml={tr['ml']}")
    wins = sum(1 for tr in would_trades if tr["r"] > 0)
    print(f"  TOTAL: {len(would_trades)} trades | wins {wins} | losses {len(would_trades)-wins} | sum R {tot_r:+.2f}")

    print("\n" + "=" * 100)
    print(f"REJECTED AT ML/COMPOSITE/RISK GATES: {len(ml_rejects)}")
    for t, s, strat, why in ml_rejects:
        print(f"  {t.astimezone(ET):%H:%M} ET {s:5s} {strat:16s} -> {why}")


if __name__ == "__main__":
    main()
