"""Trend Pullback / EMA Cloud Strategy.

Buys pullbacks in established trends instead of chasing breakouts.
Waits for price to dip into the EMA20/EMA50 value zone on low volume,
then enters on a rejection wick candle. High R:R (typically 2.5–3.5R).
"""

from __future__ import annotations

import pandas as pd
from datetime import time
from zoneinfo import ZoneInfo

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register

ET = ZoneInfo("America/New_York")


@register
class TrendPullback(Strategy):
    name = "trend_pullback"
    description = "Buys pullbacks into the EMA20/50 value zone during established trends"

    is_breakout = False
    ml_threshold = 0.53
    evaluation_horizons = ["60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.10,
        Regime.VOLATILE: 0.80,
    }
    default_params = {
        "min_er20": 0.35,       # Efficiency Ratio -- trend strength gate
        "max_vol_z": 0.5,       # max volume Z on the pullback (low-volume dip required)
        "min_wick_ratio": 0.40, # rejection wick must be ≥ 40% of candle range
        "reward_risk": 3.0,
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty:
            return None
            
        last_row = df.iloc[-1]
            
        # Early exit management for open positions (VWAP Trailing Runner)
        if ctx.position is not None:
            if ctx.position.strategy != self.name:
                return None
                
            from datetime import time
            now_time = df.index[-1].astimezone(ET).time()
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason="End of day exit (15:55 ET)",
                    price=float(last_row["close"]),
                )
                
            vwap = float(last_row["vwap"]) if pd.notna(last_row.get("vwap")) else None
            if vwap is not None:
                # If we scaled out 50% (runner), use VWAP to exit the rest
                if ctx.position.qty > 0 and abs(ctx.position.qty) < getattr(ctx.position, "initial_qty", abs(ctx.position.qty)):
                    if float(last_row["close"]) < vwap:
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason="Runner momentum faded (Close < VWAP)",
                            price=float(last_row["close"]),
                        )
                if ctx.position.qty < 0 and abs(ctx.position.qty) < getattr(ctx.position, "initial_qty", abs(ctx.position.qty)):
                    if float(last_row["close"]) > vwap:
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason="Runner momentum faded (Close > VWAP)",
                            price=float(last_row["close"]),
                        )
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]

        # Only trade once per symbol per day
        if (symbol, today) in self._traded:
            return None

        p = self.params

        # Required indicators
        for col in ("er20", "ema20", "ema50", "rsi14", "vol_z", "atr14"):
            if col not in last_row or pd.isna(last_row[col]):
                return None

        er20 = float(last_row["er20"])
        ema20 = float(last_row["ema20"])
        ema50 = float(last_row["ema50"])
        rsi14 = float(last_row["rsi14"])
        vol_z = float(last_row["vol_z"])
        atr14 = float(last_row["atr14"])

        close_px = float(last_row["close"])
        open_px = float(last_row["open"])
        high_px = float(last_row["high"])
        low_px = float(last_row["low"])

        candle_range = max(high_px - low_px, 1e-6)

        # Trend strength gate
        if er20 < p["min_er20"]:
            return None
            
        vwap = float(last_row["vwap"]) if "vwap" in last_row and pd.notna(last_row["vwap"]) else None

        is_uptrend = (ema20 > ema50) and ((ema20 - ema50) / ema50 >= 0.002)
        if vwap is not None and close_px < vwap:
            is_uptrend = False # Structural check: don't buy if price is below VWAP

        is_downtrend = (ema20 < ema50) and ((ema50 - ema20) / ema50 >= 0.002)
        if vwap is not None and close_px > vwap:
            is_downtrend = False # Structural check: don't short if price is above VWAP

        # High volume invalidates the "low volume dip" thesis
        if vol_z > p["max_vol_z"]:
            return None

        reward_risk = p["reward_risk"]

        # Long Setup (uptrend pullback)
        if is_uptrend:
            # Price dipped into the value zone (between EMA20 and EMA50 ± buffer)
            if low_px <= ema20 and low_px >= (ema50 - 0.5 * atr14):
                # RSI is cooled down (not overbought, not in freefall)
                if 40.0 <= rsi14 <= 55.0:
                    lower_wick = min(open_px, close_px) - low_px
                    wick_ratio = lower_wick / candle_range
                    # Trigger: bullish rejection candle closing back above EMA20
                    if close_px > open_px and close_px > ema20 and wick_ratio >= p["min_wick_ratio"]:
                        confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
                        stop = ema50 - 0.5 * atr14
                        self._traded.add((symbol, today))
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.ENTER_LONG,
                            confidence=round(confidence, 4),
                            strategy=self.name,
                            reason=f"Trend pullback long (er20 {er20:.2f}, wick {wick_ratio:.2f})",
                            price=close_px,
                            stop_loss=round(stop, 4),
                            scale_out_target=round(close_px + (close_px - stop) * reward_risk, 4),
                            trail_stop_dist=round(close_px - stop, 4),
                        )

        # Short Setup (downtrend pullback)
        elif is_downtrend:
            # Price popped into the value zone
            if high_px >= ema20 and high_px <= (ema50 + 0.5 * atr14):
                # RSI cooled (not oversold, not racing upward)
                if 45.0 <= rsi14 <= 60.0:
                    upper_wick = high_px - max(open_px, close_px)
                    wick_ratio = upper_wick / candle_range
                    # Trigger: bearish rejection candle closing back below EMA20
                    if close_px < open_px and close_px < ema20 and wick_ratio >= p["min_wick_ratio"]:
                        confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
                        stop = ema50 + 0.5 * atr14
                        self._traded.add((symbol, today))
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.ENTER_SHORT,
                            confidence=round(confidence, 4),
                            strategy=self.name,
                            reason=f"Trend pullback short (er20 {er20:.2f}, wick {wick_ratio:.2f})",
                            price=close_px,
                            stop_loss=round(stop, 4),
                            scale_out_target=round(close_px - (stop - close_px) * reward_risk, 4),
                            trail_stop_dist=round(stop - close_px, 4),
                        )

        return None
