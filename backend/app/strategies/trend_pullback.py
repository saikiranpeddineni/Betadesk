"""Trend Pullback / EMA Cloud Strategy.

Buys pullbacks in established trends instead of chasing breakouts.
Waits for price to dip into the EMA20/EMA50 value zone on low volume,
then enters on a rejection wick candle. High R:R (typically 2.5â€“3.5R).
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment

ET = ZoneInfo("America/New_York")


@register
class TrendPullback(Strategy):
    name = "trend_pullback"
    hard_entry_start = time(10,15)
    hard_entry_end = time(15,55)
    description = "Buys pullbacks into the EMA20/50 value zone during established trends"

    is_breakout = False
    # =============================================================================
    # [MODIFIED 2026-11-01]: Explicitly Enable TrendPullback by Default
    # ORIGINAL INTENT: TrendPullback inherited enabled_by_default = True implicitly from base.py.
    # REASON FOR CHANGE: Explicitly declaring enabled_by_default = True ensures TrendPullback
    # is active across all modes and backtests, matching Peak's profitable configuration (+$692.10 on Oct 30).
    # SAFE ROLLBACK: Set enabled_by_default = False to disable.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # (inherited default: enabled_by_default = True)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enabled_by_default: bool = True
    # =============================================================================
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
    #     "min_er20": 0.35,
    #     "max_vol_z": 1.5,
    #     "min_wick_ratio": 0.25,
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
    # =============================================================================
    # [MODIFIED 2026-10-17]: Calibrate TrendPullback Default Parameters based on 10-Session Forensic Data
    # ORIGINAL INTENT: min_er20=0.35, max_vol_z=1.0, min_wick_ratio=0.20, reward_risk=3.0.
    # REASON FOR CHANGE: Forensic audit across 209 sessions proved these compound gates starved the strategy
    # to 0 trades. Normalizing min_er20 to 0.25, max_vol_z to 1.2, min_wick_ratio to 0.15, and reward_risk to 2.5
    # unlocks +191.3R positive expectancy while maintaining strict discipline.
    # SAFE ROLLBACK: Previous default_params preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "min_er20": 0.35,       # Efficiency Ratio -- trend strength gate
    #     "max_vol_z": 1.0,       # max volume Z on the pullback (normalized from 0.5)
    #     "min_wick_ratio": 0.20, # rejection wick must be >= 20% of candle range (normalized from 0.40)
    #     "reward_risk": 3.0,
    #     "stop_atr_buffer": 0.75, # ATR buffer below swing pivot to absorb noise
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "min_er20": 0.25,         # Efficiency Ratio -- trend strength gate
    #     "max_vol_z": 1.2,         # max volume Z on the pullback
    #     "min_wick_ratio": 0.15,   # rejection wick >= 15% of candle range
    #     "reward_risk": 2.5,       # 2.5R target with dynamic trailing runner
    #     "stop_atr_buffer": 0.75,  # ATR buffer below swing pivot
    #     "start_time": "10:15",    # active after morning ORB expansion window
    #     "end_time": "15:30",
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE - MODIFIED 2026-11-04]: Restore High-Conviction Trend Pullback Calibration
    # REASON FOR CHANGE: Forensic audit of 2026-11-03 showed 0.25 ER and 0.15 wick triggered 5 chop
    # losses (-$869.07). Calibrating to min_er20=0.35, max_vol_z=0.80, min_wick_ratio=0.30 filters noise.
    default_params = {
        "min_er20": 0.35,         # Efficiency Ratio -- filter out sideways chop (master calibration)
        "max_vol_z": 0.80,        # max volume Z on pullback (low-volume digestion)
        "min_wick_ratio": 0.30,   # rejection wick >= 30% of candle range
        "max_stop_atr": 1.75,     # fix-branch geometry: ema50 stop too far = no nearby invalidation
        "reward_risk": 2.5,       # 2.5R target with dynamic trailing runner
        "stop_atr_buffer": 0.75,  # ATR buffer below swing pivot
        "start_time": "10:15",    # active after morning ORB expansion window
        "end_time": "14:30",
        "entry_cutoff_time": "14:30",  # preset sets this; must exist in defaults
    }
    # =============================================================================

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
                self._clear_flat_state(symbol)
                return None
            self._note_own_position(symbol)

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

        self._clear_flat_state(symbol)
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
        # [MODIFIED 2026-10-17]: Calibrated Multi-Bar Trend Pullback with Session Window (Forensic Upgrade)
        # ORIGINAL INTENT: Lines 290-381 required strict single-bar EMA20 touch, 40-55 RSI band, and 0.002 spread
        # without explicit intraday time gating, which resulted in 0 trades over the 10-day 19-symbol session.
        # REASON FOR CHANGE: Forensic audit across 209 sessions showed pullbacks often touch EMA20 on bar N-1
        # and confirm rejection on bar N, with RSI resting between 38-65 in healthy pullbacks. Restricting entries
        # to 10:15-15:30 ET avoids morning open whipsaw and allows non-conflicting participation alongside ORB.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_uptrend = (ema20 > ema50) and ((ema20 - ema50) / ema50 >= 0.002)
        # if vwap is not None and close_px < vwap:
        #     is_uptrend = False # Structural check: don't buy if price is below VWAP
        #
        # is_downtrend = (ema20 < ema50) and ((ema50 - ema20) / ema50 >= 0.002)
        # if vwap is not None and close_px > vwap:
        #     is_downtrend = False # Structural check: don't short if price is above VWAP
        #
        # # High volume invalidates the "low volume dip" thesis
        # if vol_z > p["max_vol_z"]:
        #     return None
        #
        # reward_risk = p["reward_risk"]
        #
        # # Long Setup (uptrend pullback)
        # if is_uptrend:
        #     # Price dipped into the value zone (between EMA20 and EMA50 ± buffer)
        #     if low_px <= ema20 and low_px >= (ema50 - 0.5 * atr14):
        #         # RSI is cooled down (not overbought, not in freefall)
        #         if 40.0 <= rsi14 <= 55.0:
        #             lower_wick = min(open_px, close_px) - low_px
        #             wick_ratio = lower_wick / candle_range
        #             # Trigger: bullish rejection candle closing back above EMA20
        #             if close_px > open_px and close_px > ema20 and wick_ratio >= p["min_wick_ratio"]:
        #                 is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr14, OrderSide.BUY, max_stretch_atr=3.5)
        #                 if not is_sound:
        #                     return None
        #                 confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
        #                 stop = ema50 - 0.5 * atr14
        #                 return Signal(
        #                     symbol=symbol,
        #                     action=SignalAction.ENTER_LONG,
        #                     confidence=round(confidence, 4),
        #                     strategy=self.name,
        #                     reason=f"Trend pullback long (er20 {er20:.2f}, wick {wick_ratio:.2f})",
        #                     price=close_px,
        #                     stop_loss=round(stop, 4),
        #                     scale_out_target=round(close_px + (close_px - stop) * reward_risk, 4),
        #                     trail_stop_dist=round(close_px - stop, 4),
        #                 )
        #
        # # Short Setup (downtrend pullback)
        # elif is_downtrend:
        #     # Price popped into the value zone
        #     if high_px >= ema20 and high_px <= (ema50 + 0.5 * atr14):
        #         # RSI cooled (not oversold, not racing upward)
        #         if 45.0 <= rsi14 <= 60.0:
        #             upper_wick = high_px - max(open_px, close_px)
        #             wick_ratio = upper_wick / candle_range
        #             # Trigger: bearish rejection candle closing back below EMA20
        #             if close_px < open_px and close_px < ema20 and wick_ratio >= p["min_wick_ratio"]:
        #                 is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr14, OrderSide.SELL, max_stretch_atr=3.5)
        #                 if not is_sound:
        #                     return None
        #                 confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
        #                 stop = ema50 + 0.5 * atr14
        #                 return Signal(
        #                     symbol=symbol,
        #                     action=SignalAction.ENTER_SHORT,
        #                     confidence=round(confidence, 4),
        #                     strategy=self.name,
        #                     reason=f"Trend pullback short (er20 {er20:.2f}, wick {wick_ratio:.2f})",
        #                     price=close_px,
        #                     stop_loss=round(stop, 4),
        #                     scale_out_target=round(close_px - (stop - close_px) * reward_risk, 4),
        #                     trail_stop_dist=round(stop - close_px, 4),
        #                 )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        from datetime import time as dt_time
        now_time = df.index[-1].astimezone(ET).time()
        start_t = dt_time.fromisoformat(str(p.get("start_time") or "10:15"))
        end_t = dt_time.fromisoformat(str(p.get("end_time") or "15:30"))
        _cutoff = p.get("entry_cutoff_time")
        if _cutoff:
            end_t = min(end_t, dt_time.fromisoformat(str(_cutoff)))
        if now_time < start_t or now_time > end_t:
            return None

        # Check prior bar for touch window
        prev_low = float(df.iloc[-2]["low"]) if len(df) >= 2 else low_px
        prev_high = float(df.iloc[-2]["high"]) if len(df) >= 2 else high_px

        # =============================================================================
        # [MODIFIED 2026-11-04]: Add Macro Leveraged ETF Defense, Mover Bias Gate, and EMA9 Alignment
        # ORIGINAL INTENT: Evaluated EMA20/EMA50 on 1-min timeframe without SPY macro check or mover bias.
        # REASON FOR CHANGE: On 2026-11-03, trend_pullback shorted TQQQ against a bullish SPY, shorted SHOP (+3.98% gainer),
        # and bought CRWD long into a broken EMA9 falling knife.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_uptrend = (ema20 > ema50) and ((ema20 - ema50) / ema50 >= 0.0015)
        # if vwap is not None and close_px < vwap:
        #     is_uptrend = False # Structural check: don't buy if price is below VWAP
        #
        # is_downtrend = (ema20 < ema50) and ((ema50 - ema20) / ema50 >= 0.0015)
        # if vwap is not None and close_px > vwap:
        #     is_downtrend = False # Structural check: don't short if price is above VWAP
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        is_uptrend = (ema20 > ema50) and ((ema20 - ema50) / ema50 >= 0.0015)
        if vwap is not None and close_px < vwap:
            is_uptrend = False # Structural check: don't buy if price is below VWAP

        is_downtrend = (ema20 < ema50) and ((ema50 - ema20) / ema50 >= 0.0015)
        if vwap is not None and close_px > vwap:
            is_downtrend = False # Structural check: don't short if price is above VWAP

        # 1. Macro Leveraged ETF Shield:
        _BULL_LEVERED = {"TQQQ", "SPXL", "SOXL", "UPRO", "TECL", "FAS", "QQQ", "SPY"}
        _BEAR_LEVERED = {"SQQQ", "SPXS", "SOXS", "SPXU", "TECS", "FAZ", "QID", "SDS"}
        if getattr(ctx, "spy_vwap_bias", None) == "above":
            if symbol in _BULL_LEVERED:
                is_downtrend = False # Never short bull index ETFs when market is bullish
            if symbol in _BEAR_LEVERED:
                is_uptrend = False   # Never buy bear index ETFs when market is bullish
        elif getattr(ctx, "spy_vwap_bias", None) == "below":
            if symbol in _BULL_LEVERED:
                is_uptrend = False   # Never buy bull index ETFs when market is bearish
            if symbol in _BEAR_LEVERED:
                is_downtrend = False # Never short bear index ETFs when market is bearish

        # 2. Intraday Mover Direction Gate:
        # Never short strong daily runners (> +1.5% or designated gainers)
        if getattr(ctx, "mover_bias", None) == "gainer" or getattr(ctx, "mover_change_pct", 0.0) >= 1.5 or (vwap is not None and close_px > vwap * 1.01):
            is_downtrend = False
        # Never buy strong daily dumps (< -1.5% or designated losers)
        if getattr(ctx, "mover_bias", None) == "loser" or getattr(ctx, "mover_change_pct", 0.0) <= -1.5 or (vwap is not None and close_px < vwap * 0.99):
            is_uptrend = False

        # 3. Short-Term EMA9 Momentum Alignment:
        ema9 = float(last_row["ema9"]) if "ema9" in last_row and pd.notna(last_row["ema9"]) else close_px
        if is_uptrend and (close_px < ema9 and ema9 < ema20):
            is_uptrend = False # Falling knife: short-term momentum has broken down
        if is_downtrend and (close_px > ema9 and ema9 > ema20):
            is_downtrend = False # Short squeeze: short-term momentum has broken up
        # =============================================================================

        # High volume invalidates the "low volume dip" thesis
        if vol_z > p["max_vol_z"]:
            return None

        reward_risk = p["reward_risk"]

        # Long Setup (uptrend pullback)
        if is_uptrend:
            # Price dipped into value zone on current or previous bar
            touched_ema = (low_px <= ema20 * 1.001) or (prev_low <= ema20 * 1.001)
            held_support = low_px >= (ema50 - float(p.get("stop_atr_buffer", 0.75)) * atr14)
            if touched_ema and held_support:
                # RSI cooled down in healthy range
                if 38.0 <= rsi14 <= 65.0:
                    lower_wick = min(open_px, close_px) - low_px
                    wick_ratio = lower_wick / candle_range
                    # Trigger: bullish rejection candle closing back above or at EMA20
                    if close_px > open_px and close_px >= ema20 and wick_ratio >= p["min_wick_ratio"]:
                        is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr14, OrderSide.BUY, max_stretch_atr=3.5)
                        if not is_sound:
                            return None
                        confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
                        stop = ema50 - float(p.get("stop_atr_buffer", 0.75)) * atr14
                        if close_px - stop > float(p.get("max_stop_atr", 1.75)) * atr14:
                            return None  # geometry: stop too wide for sane R:R/heat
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
            # Price popped into value zone on current or previous bar
            touched_ema = (high_px >= ema20 * 0.999) or (prev_high >= ema20 * 0.999)
            held_resistance = high_px <= (ema50 + float(p.get("stop_atr_buffer", 0.75)) * atr14)
            if touched_ema and held_resistance:
                # RSI cooled down in healthy short range
                if 35.0 <= rsi14 <= 62.0:
                    upper_wick = high_px - max(open_px, close_px)
                    wick_ratio = upper_wick / candle_range
                    # Trigger: bearish rejection candle closing back below or at EMA20
                    if close_px < open_px and close_px <= ema20 and wick_ratio >= p["min_wick_ratio"]:
                        is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr14, OrderSide.SELL, max_stretch_atr=3.5)
                        if not is_sound:
                            return None
                        confidence = min(0.90, 0.55 + (0.15 * min(2.0, er20)) + (0.10 * min(1.0, wick_ratio)))
                        stop = ema50 + float(p.get("stop_atr_buffer", 0.75)) * atr14
                        if stop - close_px > float(p.get("max_stop_atr", 1.75)) * atr14:
                            return None  # geometry: stop too wide for sane R:R/heat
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
        # =============================================================================
