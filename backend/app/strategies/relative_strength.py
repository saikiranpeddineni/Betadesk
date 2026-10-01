"""Relative Strength Strategy - Event Driven.

Trades the RELATIVE_LAG event type.
Looks for an asset that is lagging the market but starting to catch up.
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.events import EventType

ET = ZoneInfo("America/New_York")

@register
class RelativeStrength(Strategy):
    name = "relative_strength"
    description = "Trades RELATIVE_LAG events when an asset diverges from the sector."

    is_breakout = False
    evaluation_horizons = ["close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 0.80,
        Regime.RANGE: 0.50,
        Regime.VOLATILE: 0.90,
    }
    default_params = {
        "reward_risk": 2.5,
        "vol_z_min": 1.0,               # lag catching up needs participation
        "skip_volatile_regime": True,   # divergence fades in panic tapes
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last_row = df.iloc[-1]
        close_px = float(last_row["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close_px
                )
            # Normal exits handled by SL/TP in this strategy
            return None

        # --- Entry Logic ---
        if not self._entry_allowed(ctx, symbol, today):
            return None

        if ctx.event_type != EventType.RELATIVE_LAG:
            return None

        # 60-day ledger: PF 0.51 at 20.8% WR -- entries without volume
        # participation or during panic regimes almost never caught up.
        if self.params["skip_volatile_regime"] and ctx.regime == Regime.VOLATILE:
            return None
        # Participation requirement: for known top movers (gainers), allow 0.2 vol_z, but maintain 0.5 standard floor for general pool
        vol_z_min = 0.2 if getattr(ctx, "mover_bias", None) == "gainer" else float(self.params.get("vol_z_min", 0.5))
        if ctx.facts.volume_z < vol_z_min:
            return None

        dist_vwap = ctx.facts.distance_from_vwap_pct
        atr = float(last_row.get("atr14", close_px * 0.015))

        # Local 20-bar high/low for breakout confirmation (adaptive slice for newly scanned symbols)
        lookback = min(len(df) - 1, 20)
        if lookback < 5:
            return None
        local_df = df.iloc[-lookback:-1]
        if local_df.empty:
            return None

        local_high = float(local_df["high"].max())
        local_low = float(local_df["low"].min())

        # Long setup: High RS stock breaking local high (above VWAP leader or below VWAP catchup)
        if ctx.rs_score is not None and ctx.rs_score >= 0.65 and close_px > local_high:
            reason = (
                f"Relative Strength Leader Breakout: RS {ctx.rs_score:.2f} >= 0.65, breaking local high"
                if dist_vwap >= 0
                else f"RELATIVE_LAG Catchup: RS {ctx.rs_score:.2f} >= 0.65, breaking local high below VWAP"
            )
            risk = 1.5 * atr
            target = close_px + risk * self.params["reward_risk"]
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=0.8,
                strategy=self.name,
                reason=reason,
                price=close_px,
                stop_loss=round(close_px - risk, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(risk, 4),
            )

        # Short setup: Low RS stock breaking local low (below VWAP leader breakdown or above VWAP failure)
        if ctx.rs_score is not None and ctx.rs_score <= 0.35 and close_px < local_low:
            reason = (
                f"Relative Weakness Leader Breakdown: RS {ctx.rs_score:.2f} <= 0.35, breaking local low"
                if dist_vwap <= 0
                else f"RELATIVE_LAG Laggard Breakdown: RS {ctx.rs_score:.2f} <= 0.35, breaking local low above VWAP"
            )
            risk = 1.5 * atr
            target = close_px - risk * self.params["reward_risk"]
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=0.8,
                strategy=self.name,
                reason=reason,
                price=close_px,
                stop_loss=round(close_px + risk, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(risk, 4),
            )

        return None
