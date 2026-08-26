"""Reversal Strategy - Event Driven.

Trades the REVERSAL event type, looking for extreme displacements
that show signs of rejection (exhaustion).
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
class VwapReversion(Strategy):
    name = "vwap_reversion"  # Keeping internal name same so settings still match
    description = "Trades REVERSAL events from extreme displacements."
    default_params = {
        "atr_stop_mult": 1.5,
        "min_target_atr": 0.5,
        "skip_volatile_regime": True,   # knife-catch protection
        "require_stabilization": True,  # higher-low (long) / lower-high (short)
        "max_entry_vol_z": 6.0,         # volume climax = falling blade; stand aside
    }

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 0.10,
        Regime.TREND_DOWN: 0.10,
        Regime.RANGE: 1.20,
        Regime.VOLATILE: 1.00,
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)

    def reset(self) -> None:
        pass

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        last = df.iloc[-1]
        close = float(last["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            # Thesis: We are trading a reversion to the mean.
            # If the displacement normalizes (e.g., we cross back to VWAP), thesis is complete.
            vwap = float(last.get("vwap", close))

            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close
                )

            if ctx.position.qty > 0 and close >= vwap or ctx.position.qty < 0 and close <= vwap:
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Reversion achieved (hit VWAP)", price=close
                )

            # Thesis Broken: Displacement is getting worse again
            # We rely on trailing stops (set on entry) for this
            return None

        # --- Entry Logic ---

        # Block the noisy opening auction (REMOVED: catch early runners)

        # Only process REVERSAL events
        if ctx.event_type != EventType.REVERSAL:
            return None

        # Panic climaxes keep falling: entering at peak volume/volatility is how
        # this strategy produced its only two historical losses.
        if self.params["skip_volatile_regime"] and ctx.regime == Regime.VOLATILE:
            return None
        vol_z = float(last.get("vol_z", 0.0))
        if self.params["max_entry_vol_z"] is not None and vol_z > self.params["max_entry_vol_z"]:
            return None

        atr = float(last.get("atr14", close * 0.01))
        vwap = float(last.get("vwap", close))
        dist_vwap = ctx.facts.distance_from_vwap_pct

        # Ensure we have enough room to target
        if abs(close - vwap) < self.params["min_target_atr"] * atr:
            return None

        prev = df.iloc[-2]
        stabilized_long = not self.params["require_stabilization"] or float(prev["low"]) < float(last["low"])
        stabilized_short = not self.params["require_stabilization"] or float(prev["high"]) > float(last["high"])

        confidence = 0.8

        is_green = close > float(last["open"])
        is_red = close < float(last["open"])

        # Long Entry: Downside displacement + exhaustion + reclaiming local level
        if dist_vwap < 0 and is_green and stabilized_long:
            stop = close - self.params["atr_stop_mult"] * atr
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=f"Abnormal Downside Reversal Event ({dist_vwap:.1f}% below VWAP)",
                price=close,
                stop_loss=stop,
                take_profit=vwap,
            )

        # Short Entry: Upside displacement + exhaustion + losing local level
        if dist_vwap > 0 and is_red and stabilized_short:
            stop = close + self.params["atr_stop_mult"] * atr
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=f"Abnormal Upside Reversal Event ({dist_vwap:.1f}% above VWAP)",
                price=close,
                stop_loss=stop,
                take_profit=vwap,
            )

        return None
