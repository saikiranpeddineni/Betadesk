"""END-TO-END penny-stock gate proof: push real signals through the REAL
RiskManager.evaluate_entry with the EXACT live paper config."""
import sys
from datetime import datetime, UTC
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import numpy as np
import pandas as pd

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Signal, SignalAction, Position
from app.risk.manager import AccountContext, RiskManager

NOW = datetime(2026, 8, 25, 14, 30, tzinfo=UTC)


def bars(price: float) -> pd.DataFrame:
    """30 bars of liquid-looking tape around `price` (indicators present)."""
    rng = np.random.default_rng(7)
    closes = price * (1 + rng.normal(0, 0.004, 30).cumsum())
    idx = pd.date_range(end=pd.Timestamp(NOW), periods=30, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "open": np.r_[closes[0], closes[:-1]],
        "high": closes * 1.002, "low": closes * 0.998, "close": closes,
        "volume": 250_000.0,
        "atr14": [price * 0.02] * 30,
    }, index=idx)
    return df


def ctx(equity=98_125.14):
    return AccountContext(
        equity=equity, cash=equity, positions=[], day_pnl=0.0,
        session_start_equity=equity, peak_equity=equity, day_trades_today=0, is_paper=True)


def run(name, sym, price, stop_dist_pct, exempt):
    rm = RiskManager(RiskConfig(
        entry_order_type="market", risk_per_trade_pct=1.0, max_position_pct=25.0,
        max_open_positions=4, max_daily_loss_pct=3.0, max_drawdown_pct=20.0,
        consecutive_loss_limit=5, cooldown_minutes=1, symbol_cooldown_minutes=1,
        symbol_cooldown_escalation=True, strategy_consecutive_loss_limit=3,
        strategy_cooldown_minutes=1, max_daily_trades=50,
        no_entry_minutes_before_close=30, flatten_minutes_before_close=5,
        min_price=5.0, min_avg_dollar_volume=1_000_000.0,
        ml_confidence_threshold=0.52), MarketClock(always_open=True))
    if exempt:
        rm.live_mover_symbols = {sym}
    sig = Signal(symbol=sym, action=SignalAction.ENTER_LONG, confidence=0.8,
                 strategy="orb", reason="test", price=round(price * 1.001, 4),
                 stop_loss=round(price * (1 - stop_dist_pct / 100.0), 4))
    d = rm.evaluate_entry(sig, ctx(), bars(price), now=NOW)
    if d.approved:
        o = d.order
        print(f"[PASS] {name:38s} qty={int(o.qty):6d} @ ~{o.limit_price or sig.price:.4f} "
              f"stop={o.stop_loss:.4f} notional=${o.qty * sig.price:>10,.2f} "
              f"risk=${o.qty * abs(sig.price - o.stop_loss):,.2f}")
    else:
        print(f"[BLOCK] {name:38s} -> {d.reason}")


print("=== WITH live-mover exemption (discovered path — what pennies get) ===")
run("GIPR-like sub-$1 gainer ($0.75)", "GIPR", 0.75, 8.0, exempt=True)
run("DAIC-like $1.73 runner", "DAIC", 1.73, 6.0, exempt=True)
run("LUCY-like $1.12 mover", "LUCY", 1.12, 7.0, exempt=True)
run("FLZH-like $0.22 loser (short)", "FLZH", 0.22, 12.0, exempt=True)
run("XPON-like $6.20 small cap", "XPON", 6.20, 5.0, exempt=True)
print("\n=== WITHOUT exemption (static-pool path — proves gate still guards) ===")
run("same GIPR signal, NOT discovered", "GIPR", 0.75, 8.0, exempt=False)
run("same FLZH short, NOT discovered", "FLZH", 0.22, 12.0, exempt=False)
