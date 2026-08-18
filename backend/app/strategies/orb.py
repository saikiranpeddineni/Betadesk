"""Opening Range Breakout (ORB) - Event Driven.

Trades the EXPANSION event type when a stock breaks out of its opening range 
and price is accepted outside the range.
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
class OpeningRangeBreakout(Strategy):
    name = "orb"
    description = "Trades accepted EXPANSION events out of the opening range."
    default_params = {
        "entry_cutoff_time": "12:30",
        "atr_stop_mult": 2.0,
        "reward_risk": 2.0,
    }

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.10,
        Regime.VOLATILE: 1.00,
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()
        self._targets: dict[str, float] = {}
        self._scaled_out: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()
        self._targets.clear()
        self._scaled_out.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last = df.iloc[-1]
        close = float(last["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            target = self._targets.get(symbol)
            if target and (symbol, today) not in self._scaled_out:
                if (ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target):
                    self._scaled_out.add((symbol, today))
                    return Signal(
                        symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
                        strategy=self.name, reason="Scaled out 50% at 2R", price=close
                    )
            
            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close
                )
                
            # Thesis Broken: Momentum faded
            vwap = float(last.get("vwap", close))
            if ctx.position.qty > 0 and close < vwap:
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Momentum faded (Close < VWAP)", price=close
                )
            elif ctx.position.qty < 0 and close > vwap:
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Momentum faded (Close > VWAP)", price=close
                )
            return None

        # --- Entry Logic ---
        if (symbol, today) in self._traded:
            return None
            
        cutoff_t = time.fromisoformat(self.params["entry_cutoff_time"])
        if now_time > cutoff_t:
            return None

        # Only process EXPANSION events
        if ctx.event_type != EventType.EXPANSION:
            return None
            
        # Minimal Confirmation: We require acceptance
        if not ctx.facts.is_accepted:
            return None

        # Get ATR for risk
        atr = float(last.get("atr14", close * 0.01))
        
        # We need the ORB high/low to set a structural stop
        today_df = df[et_dates == today]
        if len(today_df) < 1:
            return None
            
        or_bars = min(15, len(today_df))
        or_high = float(today_df["high"].iloc[:or_bars].max())
        or_low = float(today_df["low"].iloc[:or_bars].min())
        
        dist_orb = ctx.facts.distance_from_orb_pct
        
        # Check Long Breakout
        if dist_orb is not None and dist_orb > 0:
            structural_stop = or_low
            safety_stop = close - self.params["atr_stop_mult"] * atr
            stop = max(structural_stop, safety_stop)
            
            risk = close - stop
            if risk <= 0:
                return None
                
            self._traded.add((symbol, today))
            self._targets[symbol] = close + self.params["reward_risk"] * risk
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=0.8,
                strategy=self.name,
                reason=f"Accepted Expansion Event: Broke above 15m OR (vol_z {ctx.facts.volume_z:.1f})",
                price=close,
                stop_loss=stop,
                omit_take_profit=True,
            )
            
        # Check Short Breakout
        if dist_orb is not None and dist_orb < 0:
            structural_stop = or_high
            safety_stop = close + self.params["atr_stop_mult"] * atr
            stop = min(structural_stop, safety_stop)
            
            risk = stop - close
            if risk <= 0:
                return None
                
            self._traded.add((symbol, today))
            self._targets[symbol] = close - self.params["reward_risk"] * risk
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=0.8,
                strategy=self.name,
                reason=f"Accepted Expansion Event: Broke below 15m OR (vol_z {ctx.facts.volume_z:.1f})",
                price=close,
                stop_loss=stop,
                omit_take_profit=True,
            )

        return None
