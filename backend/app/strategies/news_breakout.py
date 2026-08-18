"""News / Earnings Breakout Strategy - Event Driven.

Trades the SHOCK event type.
Capitalizes on massive volatility and volume spikes caused by earnings or breaking news.
"""

from __future__ import annotations

import pandas as pd
from zoneinfo import ZoneInfo
from datetime import time

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.events import EventType

ET = ZoneInfo("America/New_York")

@register
class NewsBreakout(Strategy):
    name = "news_breakout"
    description = "Trades SHOCK events on massive volume spikes (News/Earnings)"

    is_breakout = True
    evaluation_horizons = ["60m", "close"]
    
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.10,
        Regime.VOLATILE: 1.50,
    }
    
    default_params = {
        "atr_stop_mult": 2.0,       # Wider stop due to extreme volatility
        "entry_cutoff_time": "15:45",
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
        vwap = float(last_row.get("vwap", close_px))
        now_time = df.index[-1].astimezone(ET).time()

        # --- Active Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            # Force exit at 15:55 ET so we don't hold overnight
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close_px
                )
            
            atr_val = float(last_row.get("atr14", close_px * 0.01))
            # Thesis broken: Momentum faded (Give it 0.5 ATR breathing room below VWAP)
            if ctx.position.qty > 0 and close_px < (vwap - 0.5 * atr_val):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Momentum faded (Close < VWAP)", price=close_px
                )
            elif ctx.position.qty < 0 and close_px > (vwap + 0.5 * atr_val):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="Momentum faded (Close > VWAP)", price=close_px
                )
            return None

        # --- New Entry Logic ---
        if (symbol, today) in self._traded:
            return None
            
        cutoff_t = time.fromisoformat(self.params["entry_cutoff_time"])
        if now_time > cutoff_t:
            return None

        vol_z = ctx.facts.volume_z
        atr = float(last_row.get("atr14", close_px * 0.01))
        
        # Only process SHOCK events OR massive intraday volume spikes
        if ctx.event_type != EventType.SHOCK and vol_z <= 3.0:
            return None
        
        # 2. Long Setup: Price above VWAP, Gap > 0
        if close_px > vwap and ctx.facts.gap_pct > 0:
            stop = close_px - self.params["atr_stop_mult"] * atr
            self._traded.add((symbol, today))
            
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=0.9,
                strategy=self.name,
                reason=f"SHOCK Event: Massive volume rip (z {vol_z:.1f}) + Gap Up",
                price=close_px,
                stop_loss=stop,
                omit_take_profit=True,
            )

        # 3. Short Setup: Price below VWAP, Gap < 0
        if close_px < vwap and ctx.facts.gap_pct < 0:
            stop = close_px + self.params["atr_stop_mult"] * atr
            self._traded.add((symbol, today))
            
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=0.9,
                strategy=self.name,
                reason=f"SHOCK Event: Massive volume dump (z {vol_z:.1f}) + Gap Down",
                price=close_px,
                stop_loss=stop,
                omit_take_profit=True,
            )

        return None
