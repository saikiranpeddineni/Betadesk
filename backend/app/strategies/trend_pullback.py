"""Trend Pullback / EMA Cloud Strategy.

Buys pullbacks in established trends instead of chasing breakouts.
Waits for price to dip into the EMA20/EMA50 value zone on low volume,
then enters on a rejection wick candle. High R:R (typically 2.5â€“3.5R).
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment

ET = ZoneInfo("America/New_York")


@register
class TrendPullback(Strategy):
    name = "trend_pullback"
    description = "Buys pullbacks into the EMA20/50 value zone during established trends"

    is_breakout = False
    # =============================================================================
    # [MODIFIED 2026-10-12]: Calibrate TrendPullback ML Threshold to 0.48
    # ORIGINAL INTENT: ml_threshold = 0.53
    # REASON FOR CHANGE: Model probability scores on clean pullbacks center around 0.49-0.52.
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_threshold = 0.53
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-10-13]: Restore High-Conviction Trend Pullback Thresholds
    # ORIGINAL INTENT: Relaxed min_er20 to 0.25, min_wick_ratio to 0.15, max_vol_z to 1.5,
    # and ml_threshold to 0.48 to capture more frequent trend retracements.
    # REASON FOR CHANGE: Relaxed thresholds caused 362 chop trades (-$385 PnL) with repeated
    # loss streaks on AMD/MU/TSLA. Restoring the 51cb247 baseline (min_er20 0.35, min_wick 0.40,
    # max_vol_z 0.5, ml_threshold 0.53) filters out chop and restores quality.
    # SAFE ROLLBACK: Previous settings preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_threshold = 0.48
    # default_params = {
    #     "min_er20": 0.25,
    #     "max_vol_z": 1.5,
    #     "min_wick_ratio": 0.15,
    #     "reward_risk": 2.5,
    #     "stop_atr_buffer": 0.75,
    # }
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-10-14]: Normalize Pullback Island Parameters (P1-16)
    # ORIGINAL INTENT: ml_threshold was 0.53, max_vol_z 0.5, min_wick_ratio 0.40, creating an overly restrictive island.
    # REASON FOR CHANGE: Enforce P1-16: normalize ml_threshold to 0.50, max_vol_z to 1.0, and min_wick_ratio to 0.20.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_threshold = 0.53
    # default_params = {
    #     "min_er20": 0.35,
    #     "max_vol_z": 0.5,
    #     "min_wick_ratio": 0.40,
    #     "reward_risk": 3.0,
    #     "stop_atr_buffer": 0.75,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    ml_threshold = 0.50
    # =============================================================================
    evaluation_horizons = ["60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.60,
        Regime.VOLATILE: 0.80,
    }
    default_params = {
        "min_er20": 0.35,       # Efficiency Ratio -- trend strength gate
        "max_vol_z": 1.0,       # max volume Z on the pullback (normalized from 0.5)
        "min_wick_ratio": 0.20, # rejection wick must be >= 20% of candle range (normalized from 0.40)
        "reward_risk": 3.0,
        "stop_atr_buffer": 0.75, # ATR buffer below swing pivot to absorb noise
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()
        self._vwap_fade_count: dict[str, int] = {}

    def reset(self) -> None:
        self._traded.clear()
        self._vwap_fade_count.clear()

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

            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            close_px = float(last_row["close"])
            atr_val = float(last_row["atr14"]) if pd.notna(last_row.get("atr14")) else close_px * 0.01
            # =============================================================================
            # [MODIFIED 2026-10-12]: Anti-Whipsaw Runner Protection & 3-Bar Confirmation for Trend Pullback
            # ORIGINAL INTENT: Used 5-min incubation, 0.5 ATR buffer, and 2-bar confirmation with 1.20 ATR runner threshold.
            # REASON FOR CHANGE: Forensic audit revealed trend pullbacks often experience shallow VWAP undercut wicks
            # before secondary trend continuation. Widening buffer to 0.85 ATR, requiring 3 consecutive closed bars,
            # and recognizing runners at 0.80 ATR prevents premature exits and allows the engine ratchet to capture peak R.
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # profit_dist = (close_px - entry_px) if ctx.position.qty > 0 else (entry_px - close_px)
            # has_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 1.20 * atr_val)
            #
            # # Once expanded into a runner or scaled out, do NOT kill on 1-min VWAP dips --
            # # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            # if not has_runner:
            #     opened_at = getattr(ctx.position, "opened_at", None)
            #     trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0
            #
            #     # 5-minute incubation period before checking VWAP fade + 2-bar confirmation
            #     if trade_age_mins >= 5.0:
            #         close_px = float(last_row["close"])
            #         vwap = float(last_row["vwap"]) if pd.notna(last_row.get("vwap")) else close_px
            #         atr_val = float(last_row["atr14"]) if pd.notna(last_row.get("atr14")) else close_px * 0.01
            #
            #         if ctx.position.qty > 0 and close_px < (vwap - 0.5 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         elif ctx.position.qty < 0 and close_px > (vwap + 0.5 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         else:
            #             self._vwap_fade_count[symbol] = 0
            #
            #         if self._vwap_fade_count.get(symbol, 0) >= 2:
            #             return Signal(
            #                 symbol=symbol,
            #                 action=SignalAction.EXIT,
            #                 confidence=0.9,
            #                 strategy=self.name,
            #                 reason="Thesis invalidation (Close < VWAP - 0.5 ATR)",
            #                 price=close_px,
            #             )
            #     else:
            #         self._vwap_fade_count[symbol] = 0
            # return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            profit_dist = (close_px - entry_px) if ctx.position.qty > 0 else (entry_px - close_px)
            has_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 0.80 * atr_val)

            # Once expanded into a runner or scaled out, do NOT kill on 1-min VWAP dips --
            # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            if not has_runner:
                opened_at = getattr(ctx.position, "opened_at", None)
                trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0

                # 8-minute incubation period before checking VWAP fade + 3-bar confirmation with 0.85 ATR buffer
                if trade_age_mins >= 8.0:
                    close_px = float(last_row["close"])
                    vwap = float(last_row["vwap"]) if pd.notna(last_row.get("vwap")) else close_px
                    atr_val = float(last_row["atr14"]) if pd.notna(last_row.get("atr14")) else close_px * 0.01

                    if ctx.position.qty > 0 and close_px < (vwap - 0.85 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    elif ctx.position.qty < 0 and close_px > (vwap + 0.85 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    else:
                        self._vwap_fade_count[symbol] = 0

                    if self._vwap_fade_count.get(symbol, 0) >= 3:
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason="Thesis invalidation (Close < VWAP - 0.85 ATR)",
                            price=close_px,
                        )
                else:
                    self._vwap_fade_count[symbol] = 0
            return None
            # =============================================================================

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]

        # =============================================================================
        # [MODIFIED 2026-10-14]: Unify Canonical Re-Entry Management (P1-17)
        # ORIGINAL INTENT: (symbol, today) in self._traded hard-blocked any re-entry.
        # REASON FOR CHANGE: Enforce canonical _entry_allowed(ctx, symbol, today) so re-entries
        # are managed uniformly across all strategies via adaptive relock.
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (symbol, today) in self._traded:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if not self._entry_allowed(ctx, symbol, today):
            return None
        # =============================================================================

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

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Disciplined Trend Pullback Gates
        # ORIGINAL INTENT: Relaxed RSI range to 35-65, lowered trend threshold to 0.001, and inflated confidence.
        # REASON FOR CHANGE: The relaxed gates generated 362 noisy trades that choked the risk manager.
        # Restoring 51cb247 parameters (40-55 RSI, 0.002 spread, 0.5 ATR zone) eliminates false entries.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_uptrend = (ema20 > ema50) and ((ema20 - ema50) / ema50 >= 0.001)
        # ...
        # is_downtrend = (ema20 < ema50) and ((ema50 - ema20) / ema50 >= 0.001)
        # ...
        # if (low_px <= ema20 * 1.002 or prev_low <= ema20 * 1.002) and low_px >= (ema50 - 0.75 * atr14):
        #     if 35.0 <= rsi14 <= 65.0:
        # ...
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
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
                        is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr14, OrderSide.BUY, max_stretch_atr=3.5)
                        if not is_sound:
                            return None
                        confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
                        stop = ema50 - 0.5 * atr14
                        # =============================================================================
                        # [MODIFIED 2026-10-14]: Defer Day Gate to note_entry_result / mark_traded (P1-17)
                        # ORIGINAL INTENT: Added to _traded immediately upon signal generation.
                        # REASON FOR CHANGE: If an entry is rejected by risk/limits, unapproved signals burned the day.
                        # SAFE ROLLBACK: Previous line preserved below as comment.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # self._traded.add((symbol, today))
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # Consumed via mark_traded(symbol, today) on engine order approval
                        # =============================================================================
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
                        is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr14, OrderSide.SELL, max_stretch_atr=3.5)
                        if not is_sound:
                            return None
                        confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
                        stop = ema50 + 0.5 * atr14
                        # =============================================================================
                        # [MODIFIED 2026-10-14]: Defer Day Gate to note_entry_result / mark_traded (P1-17)
                        # ORIGINAL INTENT: Added to _traded immediately upon signal generation.
                        # REASON FOR CHANGE: If an entry is rejected by risk/limits, unapproved signals burned the day.
                        # SAFE ROLLBACK: Previous line preserved below as comment.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # self._traded.add((symbol, today))
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # Consumed via mark_traded(symbol, today) on engine order approval
                        # =============================================================================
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
        # =============================================================================
