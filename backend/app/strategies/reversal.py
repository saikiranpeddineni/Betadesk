"""Reversal Strategy - Event Driven.

Trades the REVERSAL event type, looking for extreme displacements
that show signs of rejection (exhaustion).
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment
from app.strategies.events import EventType

ET = ZoneInfo("America/New_York")

@register
class VwapReversion(Strategy):
    name = "vwap_reversion"  # Keeping internal name same so settings still match
    description = "Trades REVERSAL events from extreme displacements."
    # =============================================================================
    # [MODIFIED 2026-10-14]: Normalize R:R and Risk Parameters (P1-16)
    # ORIGINAL INTENT: atr_stop_mult 1.5, min_target_atr 0.5 (3:1 inverted R:R).
    # REASON FOR CHANGE: Enforce P1-16: normalize to 1.0 ATR stop and 1.5 ATR target (positive expectancy).
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "atr_stop_mult": 1.5,
    #     "min_target_atr": 0.5,
    #     "skip_volatile_regime": True,
    #     "require_stabilization": True,
    #     "max_entry_vol_z": 6.0,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-10-16]: Add start_time: 09:50 to prevent opening drive knife-catching
    # ORIGINAL INTENT: default_params lacked start_time parameter.
    # REASON FOR CHANGE: Fade entries during the opening momentum drive (09:30-09:45 ET) attempt
    # to catch falling knives before the opening range settles (e.g. COHR -$237.00 stop-out).
    # Enforcing start_time = 09:50 ET confines mean reversion to mature, stabilized sessions.
    # SAFE ROLLBACK: Previous default_params preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "atr_stop_mult": 1.0,
    #     "min_target_atr": 1.5,
    #     "skip_volatile_regime": True,   # knife-catch protection
    #     "require_stabilization": True,  # higher-low (long) / lower-high (short)
    #     "max_entry_vol_z": 6.0,         # volume climax = falling blade; stand aside
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    default_params = {
        "start_time": "09:50",          # wait for opening range uncrossing to complete
        "atr_stop_mult": 1.0,
        "min_target_atr": 1.5,
        "skip_volatile_regime": True,   # knife-catch protection
        "require_stabilization": True,  # higher-low (long) / lower-high (short)
        "max_entry_vol_z": 6.0,         # volume climax = falling blade; stand aside
    }
    # =============================================================================
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-10-30]: Re-Enable VwapReversion Exclusively for Regime.RANGE
    # ORIGINAL INTENT: VwapReversion was set to enabled_by_default = False on 2026-10-16 because
    # counter-trend fades into directional momentum thrusts (TREND_UP/TREND_DOWN) lost money.
    # REASON FOR CHANGE: Per user directive to trade differently based on market condition and profit
    # across regimes: VwapReversion is strictly gated to Regime.RANGE (blocking TREND_UP, TREND_DOWN,
    # and VOLATILE) and requires post-09:50 stabilization with wick rejection. Enabling by default
    # provides high-expectancy oscillation profits during range-bound chop.
    # SAFE ROLLBACK: Set enabled_by_default = False below to disable.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enabled_by_default: bool = False
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enabled_by_default: bool = True
    # =============================================================================

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 0.40,    # Permit extreme exhaustion fades
        Regime.TREND_DOWN: 0.40,  # Permit extreme exhaustion fades
        Regime.RANGE: 1.30,      # Mean reversion thrives in range-bound chop
        Regime.VOLATILE: 0.50,   # Selective in volatile market conditions
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._scaled_out: set[tuple[str, object]] = set()
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._scaled_out.clear()
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        last = df.iloc[-1]
        close = float(last["close"])
        open_px = float(last["open"])
        high_px = float(last["high"])
        low_px = float(last["low"])
        candle_range = max(high_px - low_px, 1e-6)
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Scale-Out & Runner Management) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            vwap = float(last.get("vwap", close))
            today = df.index[-1].tz_convert(ET).date()

            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close
                )

            # =============================================================================
            # [MODIFIED 2026-10-12]: Substantive Reversion Threshold for Scale-Out
            # ORIGINAL INTENT: Banked 50% at VWAP immediately upon contact, even if gain was only $0.05.
            # REASON FOR CHANGE: Micro-crumb scale-outs ($3-$15) cut position sizes before price can expand.
            # Require at least 0.8R or 1.0 ATR expansion before banking half, preserving full position
            # size for genuine runner acceleration.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if (symbol, today) not in self._scaled_out:
            #     if (ctx.position.qty > 0 and close >= vwap) or (ctx.position.qty < 0 and close <= vwap):
            #         self._scaled_out.add((symbol, today))
            #         return Signal(
            #             symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
            #             strategy=self.name, reason="Reversion achieved (hit VWAP) -- banking 50% profit to let runner ride", price=close
            #         )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if (symbol, today) not in self._scaled_out:
                hit_vwap = (ctx.position.qty > 0 and close >= vwap) or (ctx.position.qty < 0 and close <= vwap)
                if hit_vwap:
                    atr = float(last.get("atr14", close * 0.01))
                    risk = abs(ctx.position.avg_entry_price - ctx.position.stop_loss) if ctx.position.stop_loss else atr
                    cur_gain = (close - ctx.position.avg_entry_price) if ctx.position.qty > 0 else (ctx.position.avg_entry_price - close)
                    if cur_gain >= max(0.8 * risk, 1.0 * atr):
                        self._scaled_out.add((symbol, today))
                        return Signal(
                            symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
                            strategy=self.name, reason="Reversion achieved (hit VWAP) -- banking 50% profit to let runner ride", price=close
                        )
            # =============================================================================

            return None

        # --- Entry Logic ---

        # =============================================================================
        # [MODIFIED 2026-10-16]: Gate Reversal Strategy Against Trending Regimes
        # ORIGINAL INTENT: Entered reversals on EventType.REVERSAL regardless of trend regime.
        # REASON FOR CHANGE: Counter-trend fades into directional momentum thrusts (Regime.TREND_UP /
        # Regime.TREND_DOWN) lost 6 out of 6 trades (-$1,287.65). Mean reversion edge exists
        # exclusively in Regime.RANGE.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Only process REVERSAL events
        # if ctx.event_type != EventType.REVERSAL:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Only process REVERSAL events
        if ctx.event_type != EventType.REVERSAL:
            return None
        # =============================================================================
        # [MODIFIED 2026-10-30]: Strict Regime.RANGE Confinement for VwapReversion
        # ORIGINAL INTENT: Blocked TREND_UP and TREND_DOWN, leaving RANGE and VOLATILE open.
        # REASON FOR CHANGE: Mean reversion thrives in range-bound compression (Regime.RANGE).
        # In Regime.VOLATILE or trending regimes, momentum expansion easily overwhelms fades.
        # Confining entries strictly to ctx.regime == Regime.RANGE optimizes win rate and expectancy.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if ctx.regime != Regime.RANGE:
            return None
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-10-16]: Enforce start_time (minimum 09:50 ET floor) in VwapReversion
        # ORIGINAL INTENT: Entered reversals on EventType.REVERSAL regardless of time of day.
        # REASON FOR CHANGE: Fading opening momentum drives before 09:50 ET attempts to catch falling knives
        # (e.g. COHR -$237.00 loss at 09:45 ET). Enforcing max(start_t, 09:50) confines mean reversion to mature tapes.
        # SAFE ROLLBACK: Remove start_t check.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        configured_start = time.fromisoformat(self.params.get("start_time", "09:50"))
        start_t = max(configured_start, time(9, 50))
        if now_time < start_t:
            return None
        # =============================================================================

        today = df.index[-1].astimezone(ET).date()
        if not self._entry_allowed(ctx, symbol, today):
            return None

        atr = float(last.get("atr14", close * 0.01))
        vwap = float(last.get("vwap", close))
        dist_vwap = ctx.facts.distance_from_vwap_pct

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Standard min_target_atr (0.5 ATR) Floor
        # ORIGINAL INTENT: Required abs(close - vwap) >= 1.8 * atr during trend regimes.
        # REASON FOR CHANGE: Blocked all 11 winning reversal trades on July 30 (+$676 PnL).
        # Restoring the 51cb247 min_target_atr check (0.5 ATR) reactivates high-frequency VWAP
        # fade profitability while relying on stop_loss = close +/- 1.5*atr for risk control.
        # SAFE ROLLBACK: Previous 1.8 ATR hurdle preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
        #     if abs(close - vwap) < 1.8 * atr:
        #         return None
        # if self.params["skip_volatile_regime"] and ctx.regime == Regime.VOLATILE:
        #     return None
        # vol_z = float(last.get("vol_z", 0.0))
        # if self.params["max_entry_vol_z"] is not None and vol_z > self.params["max_entry_vol_z"]:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if abs(close - vwap) < self.params.get("min_target_atr", 1.5) * atr:
            return None
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-14]: Wick Rejection & Stabilization Re-activation (P1-16)
        # ORIGINAL INTENT: Wick rejection and stabilization were commented out to match 51cb247.
        # REASON FOR CHANGE: Enforce P1-16: require wick rejection (>= 0.15) and bar stabilization
        # to avoid catching falling knives into momentum thrusts.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # confidence = 0.80
        # is_green = close > open_px
        # is_red = close < open_px
        # if dist_vwap < 0 and is_green:
        #     ...
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        confidence = 0.80
        is_green = close > open_px
        is_red = close < open_px
        lower_wick = min(open_px, close) - low_px
        lower_wick_ratio = lower_wick / candle_range
        upper_wick = high_px - max(open_px, close)
        upper_wick_ratio = upper_wick / candle_range
        prev_bar = df.iloc[-2] if len(df) >= 2 else last
        stabilized_long = not self.params.get("require_stabilization", True) or float(last["low"]) >= float(prev_bar["low"])
        stabilized_short = not self.params.get("require_stabilization", True) or float(last["high"]) <= float(prev_bar["high"])

        # Long Entry: Downside displacement + exhaustion + reclaiming local level + lower wick rejection
        if dist_vwap < 0 and is_green and lower_wick_ratio >= 0.15 and stabilized_long:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap, atr, OrderSide.BUY, max_stretch_atr=3.5)
            if not is_sound:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-15]: Enforce Minimum 0.45% Stop Cushion in VWAP Reversal Long
            # ORIGINAL INTENT: Used close - atr_stop_mult * atr, producing 0.13%-0.24% stops on 1m bars.
            # REASON FOR CHANGE: Micro-stops (<0.40%) triggered systematic Gemini Council rejections.
            # SAFE ROLLBACK: Previous line preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop_51c = close - self.params["atr_stop_mult"] * atr
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            min_cushion_long = close * 0.0045
            stop_dist_long = max(self.params["atr_stop_mult"] * atr, min_cushion_long)
            stop_51c = close - stop_dist_long
            # =============================================================================
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=f"Abnormal Downside Reversal Event ({dist_vwap:.1f}% below VWAP, wick {lower_wick_ratio:.2f})",
                price=close,
                stop_loss=round(stop_51c, 4),
                take_profit=round(vwap, 4),
            )

        # Short Entry: Upside displacement + exhaustion + losing local level + upper wick rejection
        if dist_vwap > 0 and is_red and upper_wick_ratio >= 0.15 and stabilized_short:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap, atr, OrderSide.SELL, max_stretch_atr=3.5)
            if not is_sound:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-15]: Enforce Minimum 0.45% Stop Cushion in VWAP Reversal Short
            # ORIGINAL INTENT: Used close + atr_stop_mult * atr, producing 0.13%-0.24% stops on 1m bars.
            # REASON FOR CHANGE: Micro-stops (<0.40%) triggered systematic Gemini Council rejections.
            # SAFE ROLLBACK: Previous line preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop_short_51c = close + self.params["atr_stop_mult"] * atr
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            min_cushion_short = close * 0.0045
            stop_dist_short = max(self.params["atr_stop_mult"] * atr, min_cushion_short)
            stop_short_51c = close + stop_dist_short
            # =============================================================================
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=f"Abnormal Upside Reversal Event ({dist_vwap:.1f}% above VWAP, wick {upper_wick_ratio:.2f})",
                price=close,
                stop_loss=round(stop_short_51c, 4),
                take_profit=round(vwap, 4),
            )
        # =============================================================================


        return None
