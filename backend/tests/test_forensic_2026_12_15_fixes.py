import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from app.ai.gemini_agent import GeminiDecision, derisk_floor
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderType, Regime, Signal, SignalAction
from app.core.settings_sync import preset_hash
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.events import EventType
from app.strategies.reversal import VwapReversion


def _make_reversal_df(close_px: float = 97.0, vwap_px: float = 100.0, atr_px: float = 1.0) -> pd.DataFrame:
    idx = pd.date_range("2026-12-15 15:00", periods=70, freq="1min", tz=timezone.utc)
    df = pd.DataFrame(
        {
            "open": np.full(70, close_px),
            "high": np.full(70, close_px + 0.3),
            "low": np.full(70, close_px - 0.3),
            "close": np.full(70, close_px),
            "volume": np.full(70, 50000.0),
            "atr": np.full(70, atr_px),
            "atr14": np.full(70, atr_px),
            "vwap": np.full(70, vwap_px),
            "vwap_dist_pct": np.full(70, (close_px - vwap_px) / vwap_px * 100.0),
            "rsi2": np.full(70, 8.0),
            "er20": np.full(70, 0.15),
        },
        index=idx,
    )
    # Stabilization + wick rejection on last bar (long)
    df.loc[df.index[-2], "low"] = close_px - 0.6
    df.loc[df.index[-1], "open"] = close_px - 0.1
    df.loc[df.index[-1], "low"] = close_px - 0.5
    df.loc[df.index[-1], "high"] = close_px + 0.1
    df.loc[df.index[-1], "close"] = close_px
    return df


def test_vwap_reversion_blocks_trend_and_volatile_regimes():
    strat = VwapReversion(params={"allow_trend_regime": False})
    df = _make_reversal_df(close_px=97.0, vwap_px=100.0, atr_px=1.0)
    for bad_regime in (Regime.TREND_UP, Regime.TREND_DOWN, Regime.VOLATILE):
        ctx = StrategyContext(
            position=None,
            equity=100_000.0,
            regime=bad_regime,
            now=df.index[-1].to_pydatetime(),
            event_type=EventType.REVERSAL,
            facts=None,
        )
        assert strat.on_bar(ctx, "NET", df) is None, f"Should block {bad_regime}"

    range_ctx = StrategyContext(
        position=None,
        equity=100_000.0,
        regime=Regime.RANGE,
        now=df.index[-1].to_pydatetime(),
        event_type=EventType.REVERSAL,
        facts=None,
    )
    sig = strat.on_bar(range_ctx, "NET", df)
    assert sig is not None
    assert abs(sig.take_profit - sig.price) >= abs(sig.price - sig.stop_loss)


def test_vwap_reversion_blocks_inverted_raw_rr():
    strat = VwapReversion()
    # Close 99.3 vs VWAP 100.0 (reward 0.7), ATR 1.0 (stop 1.0) -> raw R:R 0.7 < 1.0
    df = _make_reversal_df(close_px=99.3, vwap_px=100.0, atr_px=1.0)
    ctx = StrategyContext(
        position=None,
        equity=100_000.0,
        regime=Regime.RANGE,
        now=df.index[-1].to_pydatetime(),
        event_type=EventType.REVERSAL,
        facts=None,
    )
    assert strat.on_bar(ctx, "AAOI", df) is None


def test_allow_gemini_hard_reject_default_and_preset():
    cfg = RiskConfig()
    assert cfg.allow_gemini_hard_reject is False

    dec = GeminiDecision("REJECTED", 0.9, "HIGH", "Counter-trend trap", 0.0)
    floored = derisk_floor(dec)
    assert floored.verdict == "DERISK"

    preset_path = Path("backend/app/presets/active_settings.json")
    data = json.loads(preset_path.read_text(encoding="utf-8"))
    rc = data["risk_config"]
    assert rc["entry_order_type"] == "marketable_limit"
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align Preset ml_hard_floor Assertion to Option 1 (0.0)
    # ORIGINAL INTENT: Pinned rc["ml_hard_floor"] == 0.40 before continuous SignalPipeline derisking.
    # REASON FOR CHANGE: Option 1 relies on continuous SignalPipeline (0.30x..1.0x) instead of hard 0.40 block.
    # SAFE ROLLBACK: Restore `assert rc["ml_hard_floor"] == 0.40`.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc["ml_hard_floor"] == 0.40
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    assert rc["ml_hard_floor"] == 0.0
    # =========================================================================
    assert rc["allow_gemini_hard_reject"] is True
    assert rc["max_dollar_risk"] == 500.0
    assert rc["risk_per_trade_pct"] == 0.5
    assert rc["keep_trend_partials"] is True
    assert rc["defer_runner_partials"] is True
    assert data["content_hash"] == preset_hash(data)

    runner_cfg = RiskConfig(defer_runner_partials=True, keep_trend_partials=True)
    for strat_name in ("bear_momentum", "orb", "gap_and_go", "news_breakout"):
        assert runner_cfg.defer_partials(strat_name) is True
    assert runner_cfg.defer_partials("trend_pullback") is False


def test_marketable_limit_bounds_vwap_reversion_entry():
    cfg = RiskConfig(entry_order_type="marketable_limit", max_dollar_risk=400.0, risk_per_trade_pct=0.5)
    rm = RiskManager(cfg, MarketClock())
    df = _make_reversal_df(close_px=97.0, vwap_px=100.0, atr_px=1.0)
    sig = Signal(
        symbol="NET",
        action=SignalAction.ENTER_LONG,
        confidence=0.80,
        strategy="vwap_reversion",
        reason="test",
        price=97.0,
        stop_loss=96.0,
        take_profit=100.0,
    )
    ctx = AccountContext(
        equity=100_000.0,
        cash=100_000.0,
        buying_power=200_000.0,
        positions=[],
        day_pnl=0.0,
        peak_equity=100_000.0,
        session_start_equity=100_000.0,
        session_peak_equity=100_000.0,
        day_trades_today=0,
    )
    dec = rm.evaluate_entry(sig, ctx, df, now=df.index[-1].to_pydatetime())
    assert dec.approved
    assert dec.order is not None
    assert dec.order.order_type == OrderType.LIMIT
    assert dec.order.limit_price is not None and dec.order.limit_price > 97.0
    assert dec.order.qty * abs(97.0 - dec.order.stop_loss) <= 200.0  # 50% cap of $400


def test_engine_gemini_hard_reject_predicate():
    # Verify engine's _is_council_rejected predicate matches derisked LLM REJECTED verdicts
    dec = derisk_floor(GeminiDecision("REJECTED", 0.9, "HIGH", "Counter-trend fade", 0.0))
    assert dec.verdict == "DERISK"
    assert str(dec.reason).startswith("[derisked at ")

