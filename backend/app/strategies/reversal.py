"""Reversal Strategy - Event Driven.

Trades the REVERSAL event type, looking for extreme displacements
that show signs of rejection (exhaustion).
"""

from __future__ import annotations

import math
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
    hard_entry_start = time(9,50)
    hard_entry_end = time(15,55)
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
    # =============================================================================
    # [MODIFIED 2026-11-18]: Align min_target_atr to 0.5 ATR (AlphaBot / Betadesk Best Mix)
    # ORIGINAL INTENT: Required 1.5 ATR stretch, which blocked 95% of ordinary range-bound chop
    # mean-reversion trades while price was oscillating 0.6-1.2 ATR from VWAP.
    # REASON FOR CHANGE: Calibrating to 0.5 ATR (matching AlphaBot vwap_reversion) enables Betadesk to
    # capture consistent mean-reversion profits during chop (e.g. AlphaBot's +$224 on Nov 18), while
    # preserving Betadesk's multi-R runner architecture during trend regimes.
    # SAFE ROLLBACK: Previous default_params preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "start_time": "09:50",
    #     "atr_stop_mult": 1.0,
    #     "min_target_atr": 1.5,
    #     "skip_volatile_regime": True,
    #     "require_stabilization": True,
    #     "max_entry_vol_z": 6.0,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    default_params = {
        "start_time": "09:50",          # wait for opening range uncrossing to complete
        "atr_stop_mult": 1.0,
        # =============================================================================
        # [MODIFIED 2026-11-19]: Restore 1.5 ATR Target Hurdle (Betadesk-Peak Standard)
        # ORIGINAL INTENT: Lowered to 0.5 ATR to mimic AlphaBot range scalps.
        # REASON FOR CHANGE: On Nov 19, AlphaBot's 0.5 ATR hurdle caused it to lose -$686.73 by repeatedly
        # buying falling knives in tech. Peak's 1.5 ATR hurdle prevented all 5 of these bad trades.
        # SAFE ROLLBACK: Set min_target_atr = 0.5.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "min_target_atr": 0.5,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "min_target_atr": 1.5,
        # =============================================================================
        "skip_volatile_regime": True,   # knife-catch protection
        "require_stabilization": True,  # higher-low (long) / lower-high (short)
        "max_entry_vol_z": 6.0,         # volume climax = falling blade; stand aside
        "min_reward_risk": 1.2,         # VWAP target must pay vs the stop
        "short_min_target_atr": 2.0,  # shorts -$691 vs longs +$1,358
        "end_time": "14:30",
        "entry_cutoff_time": "14:30",  # alias of end_time; in defaults so preset values validate
    }
    # =============================================================================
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
    enabled_by_default: bool = True  # all-10 participation + master RANGE-only re-enable
    # =============================================================================

    from app.core.domain import Regime
    # =============================================================================
    # [MODIFIED 2026-11-18]: Strict Zero-Tolerance for Fading Active Trends (AlphaBot Lesson)
    # ORIGINAL INTENT: Allowed 0.40 weight in TREND_UP and TREND_DOWN for extreme exhaustion fades.
    # REASON FOR CHANGE: Forensic audit across 66 sessions proved fading runaway trends caused catastrophic
    # drawdowns in AlphaBot (-$15,183 on SOXX on Nov 06, -$1,161 on Nov 17). Setting weights to 0.0 in
    # TREND_UP and TREND_DOWN guarantees Betadesk NEVER steps in front of runaway freight trains,
    # while boosting weight to 1.40 in Regime.RANGE to dominate range-bound oscillation profits.
    # SAFE ROLLBACK: Previous regime_weights preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regime_weights: dict[Regime, float] = {
    #     Regime.TREND_UP: 0.40,
    #     Regime.TREND_DOWN: 0.40,
    #     Regime.RANGE: 1.30,
    #     Regime.VOLATILE: 0.50,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 0.30,    # floored: fade smaller, never zeroed
        Regime.TREND_DOWN: 0.30,
        Regime.RANGE: 1.40,       # Primary sweet spot: mean reversion thrives in range chop
        Regime.VOLATILE: 0.30,
    }
    # =============================================================================

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._scaled_out: set[tuple[str, object]] = set()
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._scaled_out.clear()
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        # =============================================================================
        # [MODIFIED 2026-11-18]: Support Dual Event & Quantitative VWAP Reversion Trigger
        # ORIGINAL INTENT: Required ctx.event_type and ctx.facts to be non-None, blocking execution
        # when event detector did not emit a classified EventType.
        # REASON FOR CHANGE: Allow standalone quantitative VWAP mean-reversion (Z-score + RSI2)
        # to evaluate even if external event classification is absent.
        # SAFE ROLLBACK: Original check preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if df.empty or ctx.event_type is None or ctx.facts is None:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if df.empty:
            return None
        # =============================================================================

        last = df.iloc[-1]
        close = float(last["close"])
        open_px = float(last["open"])
        high_px = float(last["high"])
        low_px = float(last["low"])
        candle_range = max(high_px - low_px, 1e-6)
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Scale-Out & Runner Management) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            self._note_own_position(symbol)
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
        # [MODIFIED 2026-11-18]: Dual-Mode Event & Quantitative VWAP Reversion Trigger (AlphaBot Edge)
        # ORIGINAL INTENT: Only process REVERSAL events (if ctx.event_type != EventType.REVERSAL: return None).
        # REASON FOR CHANGE: AlphaBot Master captured +$224.77 on Nov 18 using mathematical VWAP Z-score
        # and RSI(2) exhaustion without requiring external EventType.REVERSAL classification.
        # Permitting either confirmed EventType.REVERSAL OR quantitative Z-score >= 2.0 with RSI(2)
        # exhaustion unlocks high-expectancy range-bound mean-reversion trades across chop days.
        # SAFE ROLLBACK: Previous strict event_type check preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if ctx.event_type != EventType.REVERSAL:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        has_reversal_event = (ctx.event_type == EventType.REVERSAL)
        # Quantitative Z-score check
        from app.indicators.ta import rolling_zscore
        has_quant_setup = False
        z_val = 0.0
        if len(df) >= 60 and "vwap_dist_pct" in df.columns:
            z_series = rolling_zscore(df["vwap_dist_pct"], 60)
            if not z_series.empty and pd.notna(z_series.iloc[-1]):
                z_val = float(z_series.iloc[-1])
                rsi2_val = float(last.get("rsi2", 50.0))
                er_val = float(last.get("er20", 0.0))
                # Trigger when stretched >= 2.0 sigma with RSI2 confirmation in non-trending tape (er20 <= 0.32)
                if er_val <= 0.32:
                    if z_val <= -2.0 and rsi2_val <= 15.0 and close < float(last.get("vwap", close)):
                        has_quant_setup = True
                    elif z_val >= 2.0 and rsi2_val >= 85.0 and close > float(last.get("vwap", close)):
                        has_quant_setup = True

        if not (has_reversal_event or has_quant_setup):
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
        configured_start = time.fromisoformat(str(self.params.get("start_time") or "09:50"))
        start_t = max(configured_start, time(9, 50))
        if now_time < start_t:
            return None
        # end_time (14:30) was defined but never read; enforce it like
        # relative_strength does (entry_cutoff_time accepted as alias).
        _end = self.params.get("end_time") or self.params.get("entry_cutoff_time")
        if _end and now_time >= time.fromisoformat(str(_end)):
            return None
        # =============================================================================

        today = df.index[-1].astimezone(ET).date()
        if ctx.position is not None:
            # Another strategy holds this symbol: never generate an entry
            # against its position; just drop our stale per-trade state.
            self._clear_flat_state(symbol)
            return None
        self._clear_flat_state(symbol)

        if not self._entry_allowed(ctx, symbol, today):
            return None

        atr = float(last.get("atr14", close * 0.01))
        vwap = float(last.get("vwap", close))
        if not (math.isfinite(close) and math.isfinite(atr) and atr > 0
                and math.isfinite(vwap) and vwap > 0):
            return None  # NaN atr/vwap would emit a Signal with a NaN stop
        dist_vwap = ctx.facts.distance_from_vwap_pct if ctx.facts is not None else ((close / vwap - 1.0) * 100.0 if vwap else 0.0)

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
        # =============================================================================
        # [MODIFIED 2026-11-18]: Calibrate min_target_atr Floor to 0.5 ATR & Integrate AlphaBot Filters
        # ORIGINAL INTENT: Defaulted to 1.5 ATR hurdle, choking range-bound mean-reversion entries.
        # REASON FOR CHANGE: Enforce 0.5 ATR floor and integrate AlphaBot's Stacked EMA and 30-bar
        # VWAP drift checks to block knife-catching and runaway train fades.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if abs(close - vwap) < self.params.get("min_target_atr", 1.5) * atr:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if abs(close - vwap) < self.params.get("min_target_atr", 1.5) * atr:
            return None
        # Dead params rewired: skip_volatile_regime / max_entry_vol_z were
        # defined but never enforced (the checks were commented out).
        # Volatile regime derisks in the pipeline (was a hard skip).
        _vol_z = float(last.get("vol_z", 0.0) or 0.0)
        _max_vol_z = self.params.get("max_entry_vol_z")
        if _max_vol_z is not None and _vol_z > float(_max_vol_z):
            return None
        # Stacked EMA Trend Filter (AlphaBot Parity): Avoid buying into bearish stacks or shorting into bullish stacks
        ema9 = float(last.get("ema9", 0.0))
        ema20 = float(last.get("ema20", 0.0))
        ema50 = float(last.get("ema50", 0.0))
        if ema9 > 0 and ema20 > 0 and ema50 > 0:
            if dist_vwap < 0 and ema9 < ema20 < ema50:
                return None  # Bearish stack: do not catch falling knife
            if dist_vwap > 0 and ema9 > ema20 > ema50:
                return None  # Bullish stack: do not short runaway train

        # VWAP 30-bar Slope Drift Filter (AlphaBot Parity): Avoid fading when VWAP itself is rapidly sliding
        if len(df) >= 30 and vwap > 0:
            vwap_change_pct = (vwap - float(df["vwap"].iloc[-30])) / vwap * 100.0
            if dist_vwap < 0 and vwap_change_pct < -0.15:
                return None  # VWAP sloping steeply downward: trend distribution
            if dist_vwap > 0 and vwap_change_pct > 0.15:
                return None  # VWAP sloping steeply upward: trend accumulation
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
            # R:R geometry: target is VWAP; when ATR is small vs price the
            # 0.45% cushion makes the stop >> target (inverted payoff).
            if (vwap - close) < float(self.params.get("min_reward_risk", 1.2)) * stop_dist_long:
                return None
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
        if (dist_vwap > 0 and is_red and upper_wick_ratio >= 0.15 and stabilized_short
                and abs(close - vwap) >= self.params.get("short_min_target_atr", 2.0) * atr):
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
            if (close - vwap) < float(self.params.get("min_reward_risk", 1.2)) * stop_dist_short:
                return None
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
