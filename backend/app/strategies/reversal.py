"""Reversal Strategy - Event Driven.

Trades the REVERSAL event type, looking for extreme displacements
that show signs of rejection (exhaustion).
"""

from __future__ import annotations

import pandas as pd
from zoneinfo import ZoneInfo
from datetime import time

from app.core.domain import Signal, SignalAction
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
            
            ema9 = float(last.get("ema9", close))
            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close
                )
                
            if ctx.position.qty > 0 and close >= vwap:
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Reversion achieved (hit VWAP)", price=close
                )
            elif ctx.position.qty < 0 and close <= vwap:
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Reversion achieved (hit VWAP)", price=close
                )
                
            # Thesis Broken: Displacement is getting worse again
            # We rely on trailing stops (set on entry) for this
            return None

        # --- Entry Logic ---
        
        # Block the noisy opening auction
        mins_since_open = (now_time.hour - 9) * 60 + now_time.minute - 30
        if mins_since_open < 15:
            return None
        
        # Only process REVERSAL events
        if ctx.event_type != EventType.REVERSAL:
            return None
            
        atr = float(last.get("atr14", close * 0.01))
        vwap = float(last.get("vwap", close))
        dist_vwap = ctx.facts.distance_from_vwap_pct
        
        # Ensure we have enough room to target
        if abs(close - vwap) < self.params["min_target_atr"] * atr:
            return None

        confidence = 0.8
        
        is_green = close > float(last["open"])
        is_red = close < float(last["open"])

        # Long Entry: Downside displacement + exhaustion + reclaiming local level
        if dist_vwap < 0 and is_green:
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
        if dist_vwap > 0 and is_red:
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
