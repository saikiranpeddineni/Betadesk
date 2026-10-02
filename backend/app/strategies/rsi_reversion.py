"""RSI(2) dip-buy reversion (Connors-style, adapted intraday).

Buy brief panic dips inside an intact intraday uptrend: RSI(2) at an
extreme low while price holds above a rising EMA50. Exits on RSI(2)
normalization or the protective bracket. Long-only by design -- upward
drift makes the short side structurally weaker.
"""

from __future__ import annotations

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register


@register
class Rsi2Reversion(Strategy):
    name = "rsi2_reversion"
    description = "Buy RSI(2) panic dips inside an intact intraday uptrend"
    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.00,
        Regime.TREND_DOWN: 0.10,  # Do not dip-buy falling knives on trend-down days
        Regime.RANGE: 1.30,       # Primary sweet spot for mean reversion
        Regime.VOLATILE: 0.40,
    }

    default_params = {
        "rsi2_entry": 5.0,        # Extreme panic dip only (5.0 vs 10.0)
        "rsi2_exit": 80.0,
        "rsi2_profit_r": 1.75,    # Target at least 1.75R before normalization exit to preserve runners
        "scale_out_half": False,  # Default False: full exit captures heavy triple-digit profit
        "ema_slope_lookback": 15,
        "atr_stop_mult": 2.0,     # 2.0x ATR breathing room to prevent 1-minute noise shakeouts
        "min_stop_pct": 0.006,    # 0.60% minimum stop cushion
        "reward_risk": 2.0,       # Target 2.0R for positive asymmetry
        "skip_volatile_regime": True,
        "require_stabilization": True,
        "enable_short": False,  # Long-only by default (canonical Connors RSI2) to avoid fighting upward equity drift
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled=enabled)
        self._scaled_out: set[str] = set()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        if len(df) < 70:
            return None
        last = df.iloc[-1]
        if any(pd.isna(last.get(c)) for c in ("rsi2", "ema50", "atr14")):
            return None
        close = float(last["close"])
        rsi2 = float(last["rsi2"])
        atr = float(last["atr14"])

        # Release scale-out memory once position is flat
        if ctx.position is None or ctx.position.strategy != self.name:
            self._scaled_out.discard(symbol)

        # --- Position Management (Symmetric Profit Harvest) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            from datetime import time
            from zoneinfo import ZoneInfo
            ET = ZoneInfo("America/New_York")
            now_time = df.index[-1].astimezone(ET).time()
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason="End of day exit (15:55 ET)",
                    price=close,
                )

            # Avoid premature exit: Only exit on RSI normalization IF trade has achieved structural profit target (>= 1.75 ATR)
            entry_px = ctx.position.avg_entry_price
            min_profit_r = p.get("rsi2_profit_r", 1.75)
            initial = ctx.position.initial_qty
            is_runner = initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99

            # True Financial Risk Unit (in sync with portfolio tracker's initial_risk_per_share)
            stop_px = ctx.position.stop_loss
            if stop_px is not None and abs(entry_px - stop_px) > 1e-4:
                risk_unit = abs(entry_px - stop_px)
            else:
                risk_unit = max(entry_px * p.get("min_stop_pct", 0.006), p.get("atr_stop_mult", 1.5) * atr)

            # Active runners: Let them run with the progressive profit ladder!
            # Only exit runner if extreme exhaustion spike (RSI >= 95 or <= 5) or EOD (15:55 ET)
            if is_runner:
                if (ctx.position.qty > 0 and rsi2 >= 95.0 and (close - entry_px) >= 2.5 * atr) or \
                   (ctx.position.qty < 0 and rsi2 <= 5.0 and (entry_px - close) >= 2.5 * atr):
                    profit_dist = (close - entry_px) if ctx.position.qty > 0 else (entry_px - close)
                    r_mult = profit_dist / risk_unit
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.EXIT,
                        confidence=1.0,
                        strategy=self.name,
                        reason=f"Exhaustion peak harvest on runner (RSI2 {rsi2:.0f}, +{r_mult:.1f}R)",
                        price=close,
                    )
                return None

            if ctx.position.qty > 0:
                profit_dist = close - entry_px
                min_dist = max(min_profit_r * atr, entry_px * 0.0075)
                if rsi2 >= p["rsi2_exit"] and profit_dist >= min_dist:
                    can_scale = p.get("scale_out_half", False) and abs(ctx.position.qty) >= 2 and symbol not in self._scaled_out
                    action = SignalAction.SCALE_OUT_HALF if can_scale else SignalAction.EXIT
                    if action == SignalAction.SCALE_OUT_HALF:
                        self._scaled_out.add(symbol)
                    norm_label = "bank 50%" if action == SignalAction.SCALE_OUT_HALF else "full exit"
                    r_mult = profit_dist / risk_unit
                    return Signal(
                        symbol=symbol,
                        action=action,
                        confidence=0.9,
                        strategy=self.name,
                        reason=f"RSI(2) profit normalization ({norm_label}, {rsi2:.0f}, +{r_mult:.1f}R)",
                        price=close,
                    )
            elif ctx.position.qty < 0:
                profit_dist = entry_px - close
                min_dist = max(min_profit_r * atr, entry_px * 0.0075)
                if rsi2 <= (100 - p["rsi2_exit"]) and profit_dist >= min_dist:
                    can_scale = p.get("scale_out_half", False) and abs(ctx.position.qty) >= 2 and symbol not in self._scaled_out
                    action = SignalAction.SCALE_OUT_HALF if can_scale else SignalAction.EXIT
                    if action == SignalAction.SCALE_OUT_HALF:
                        self._scaled_out.add(symbol)
                    norm_label = "bank 50%" if action == SignalAction.SCALE_OUT_HALF else "full exit"
                    r_mult = profit_dist / risk_unit
                    return Signal(
                        symbol=symbol,
                        action=action,
                        confidence=0.9,
                        strategy=self.name,
                        reason=f"RSI(2) profit normalization ({norm_label}, {rsi2:.0f}, +{r_mult:.1f}R)",
                        price=close,
                    )
            return None

        ema20_now = float(last["ema20"]) if pd.notna(last.get("ema20")) else 0.0
        ema50_now = float(last["ema50"]) if pd.notna(last.get("ema50")) else 0.0
        vwap_now = float(last["vwap"]) if pd.notna(last.get("vwap")) else 0.0

        bar_tr = float(last["high"]) - float(last["low"])
        effective_atr = max(atr, bar_tr)
        is_green = close > float(last["open"])
        is_red = close < float(last["open"])

        if atr <= 0:
            return None

        if self.params["skip_volatile_regime"] and ctx.regime == Regime.VOLATILE:
            return None

        # Do not buy panic dips on market trend-down days (avoid falling knives)
        if ctx.regime == Regime.TREND_DOWN:
            return None

        prev_bar = df.iloc[-2]
        prev_rsi2 = float(prev_bar.get("rsi2", 50.0))
        stabilized_long = not self.params["require_stabilization"] or float(last["low"]) >= float(prev_bar["low"])
        stabilized_short = not self.params["require_stabilization"] or float(last["high"]) <= float(prev_bar["high"])

        # Macro Trend Filters: Strict VWAP & EMA alignment prevents longing falling knives
        macro_uptrend = (close >= vwap_now) and (ema20_now >= ema50_now or close >= ema50_now)
        macro_downtrend = (close <= vwap_now) and (ema20_now <= ema50_now or close <= ema50_now)

        # Long Entry: Extreme RSI(2) panic dip (<= 5) inside an established macro uptrend
        is_oversold_dip = (prev_rsi2 <= p["rsi2_entry"]) or (rsi2 <= p["rsi2_entry"])
        if is_oversold_dip and macro_uptrend and is_green and stabilized_long:
            stop_dist = max(close * p.get("min_stop_pct", 0.006), p["atr_stop_mult"] * effective_atr)
            stop = close - stop_dist
            risk = stop_dist
            min_dip = min(prev_rsi2, rsi2)
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=min(0.85, 0.60 + max(0.0, p["rsi2_entry"] - min_dip) * 0.03),
                strategy=self.name,
                reason=f"Extreme RSI(2) {min_dip:.1f} dip in Uptrend (Green Reversal)",
                price=close,
                stop_loss=round(stop, 4),
                take_profit=round(close + p["reward_risk"] * risk, 4),
                scale_out_target=round(close + 1.2 * risk, 4),
                trail_stop_dist=round(risk, 4),
            )

        # Short Entry: Extreme RSI(2) overbought spike (>= 95) inside an established macro downtrend (only if enable_short=True)
        if p.get("enable_short", False):
            short_entry_thresh = 100 - p["rsi2_entry"]
            is_overbought_spike = (prev_rsi2 >= short_entry_thresh) or (rsi2 >= short_entry_thresh)
            if is_overbought_spike and macro_downtrend and is_red and stabilized_short:
                stop_dist = max(close * p.get("min_stop_pct", 0.006), p["atr_stop_mult"] * effective_atr)
                stop = close + stop_dist
                risk = stop_dist
                max_spike = max(prev_rsi2, rsi2)
                return Signal(
                    symbol=symbol,
                    action=SignalAction.ENTER_SHORT,
                    confidence=min(0.85, 0.60 + max(0.0, max_spike - short_entry_thresh) * 0.03),
                    strategy=self.name,
                    reason=f"Extreme RSI(2) {max_spike:.1f} spike in Downtrend (Red Reversal)",
                    price=close,
                    stop_loss=round(stop, 4),
                    take_profit=round(close - p["reward_risk"] * risk, 4),
                    scale_out_target=round(close - 1.2 * risk, 4),
                    trail_stop_dist=round(risk, 4),
                )

        return None
