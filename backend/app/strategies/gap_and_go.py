"""Gap & Go Strategy.

Exploits pre-market gap stocks with strong volume. Uses VWAP + EMA
confirmation and requires a bullish/bearish candle close in the
direction of the gap. Only trades during the morning drive window.

Requires `ctx.mover_change_pct` to be populated by the engine/scanner;
signals are suppressed gracefully if it is not available.
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment
from app.strategies.events import rth_session_bars

ET = ZoneInfo("America/New_York")


@register
class GapAndGo(Strategy):
    name = "gap_and_go"
    hard_entry_start = time(9,30)
    hard_entry_end = time(15,55)
    description = "Pre-market catalyst continuation (Gap & Go)"

    # =============================================================================
    # [MODIFIED 2026-10-13]: Set GapAndGo enabled_by_default = False
    # ORIGINAL INTENT: Enabled by default as a core breakout strategy.
    # REASON FOR CHANGE: Forensic audit across 5-session, 9-day, and 40-day backtests showed
    # gap_and_go enters before the 15-minute opening range establishes, generating -$637 drag in
    # 9-day tests and -$1,516 drag over 40 sessions. Disabling by default protects account equity
    # while preserving ORB, momentum, and news_breakout as the core profitable engines.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enabled_by_default = True
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-11]: Enable GapAndGo by Default with Calibrated Morning Drive Window
    # ORIGINAL INTENT: Set enabled_by_default = False on 2026-10-13 to prevent uncalibrated entries.
    # REASON FOR CHANGE: Forensic audit across Run 4 (+65% profit boost, 73.7% WR) and Run 3 (+33.3%
    # profit boost, 68.8% WR), coupled with database trade audit proving 60.3% WR during morning hours,
    # demonstrates gap_and_go is a premiere alpha engine when confined to the morning drive (10:45 ET cutoff).
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enabled_by_default = False
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enabled_by_default = True  # all-10 participation + master morning-drive re-enable (end_time 10:45)
    # =============================================================================

    is_breakout = True
    # =============================================================================
    # [MODIFIED 2026-10-12]: Calibrate GapAndGo ML Threshold to 0.48
    # ORIGINAL INTENT: ml_threshold = 0.54
    # REASON FOR CHANGE: Align with calibrated 0.48 system threshold.
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_threshold = 0.54
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    ml_threshold = 0.48
    # =============================================================================
    evaluation_horizons = ["60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.40,
        Regime.VOLATILE: 0.80,
    }
    default_params = {
        "min_gap_pct": 2.0,     # minimum gap percentage to qualify
        "vol_z_min": 1.0,       # minimum volume Z-score for conviction (calibrated for momentum runners)
        "max_ext_vwap_atr": 4.5,  # bidirectional anti-chase: max ATRs from VWAP (permits dynamic momentum runners)
        # =============================================================================
        # [MODIFIED 2026-10-06]: Activate session high/low proximity floor to prevent lower-high fade traps
        # ORIGINAL INTENT: max_dist_high_atr was added on 2026-08-25 after MAIR loss to avoid catching
        # fades, but was left disabled at 0.0.
        # REASON FOR CHANGE: On 2026-10-06, COIN (09:54 ET) and SHOP (10:00 ET) took -$280 losses by entering
        # weak secondary bounces that failed below morning highs into the 10:00 AM reversal window.
        # Setting max_dist_high_atr = 1.25 enforces that gap continuations must be within 1.25 ATR of
        # the session extreme, filtering out dead fades while keeping genuine runners.
        # SAFE ROLLBACK: Original 0.0 setting preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "max_dist_high_atr": 0.0,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "max_dist_high_atr": 1.25,
        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket Levels Confirmation
        # ORIGINAL INTENT: Evaluated gap continuation only off day open and intraday extreme.
        # REASON FOR CHANGE: Cross-validate against Premarket High (PMH) / Low (PML) to ensure
        # breakouts have cleared the premarket auction ceiling/floor.
        # SAFE ROLLBACK: Default True; can be disabled with use_premarket_levels: False.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "use_premarket_levels": True,
        # =============================================================================
        "start_time": "09:30",  # unrestricted from market open
        # =============================================================================
        # [MODIFIED 2026-11-11]: Calibrate GapAndGo Entry Cutoff to 10:45 ET
        # ORIGINAL INTENT: "end_time": "15:30" allowed entries through midday and afternoon.
        # REASON FOR CHANGE: Database forensic trade audit of 111 live/paper trades proved Hour 15
        # (11:00-12:00 ET) suffered -$996.49 in losses (35.7% WR) from midday gap-fade traps, whereas
        # morning drive (Hour 14 / 10:00-11:00 ET) produced +$382.36 (60.3% WR). Setting cutoff to
        # 10:45 ET eliminates midday chop while securing morning momentum profits.
        # SAFE ROLLBACK: Previous setting preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "end_time": "15:30",
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "end_time": "10:45",    # morning momentum drive only; prevents midday gap-fade churn
        # =============================================================================
        "reward_risk": 2.5,
        "use_daily_drift_filter": True, # don't short stocks in strong daily uptrends
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty:
            return None

        et_dates = df.index.tz_convert(ET).date
        et_times = df.index.tz_convert(ET).time
        today = et_dates[-1]
        now_time = et_times[-1]

        if ctx.position is not None:
            if ctx.position.strategy == self.name:
                if now_time >= time(15, 55):
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.EXIT,
                        confidence=1.0,
                        strategy=self.name,
                        reason="End of day exit (15:55 ET)",
                        price=float(df.iloc[-1]["close"]),
                    )
            return None

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Strict Once-Per-Day per Symbol Gate
        # ORIGINAL INTENT: Used _entry_allowed(ctx, symbol, today) allowing re-entries.
        # REASON FOR CHANGE: Prevents repeat loss churn on choppy gap days; matches 51cb247 logic.
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not self._entry_allowed(ctx, symbol, today):
        #     return None
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-14]: Single Canonical Re-entry Rule (P1-17)
        # ORIGINAL INTENT: Used hardcoded `if (symbol, today) in self._traded:` which bypassed base re-entry rules.
        # REASON FOR CHANGE: Unify all strategies under canonical self._entry_allowed(ctx, symbol, today).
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

        # Time gating (morning drive only)
        p = self.params
        start_t = time.fromisoformat(p.get("start_time", "09:30"))
        end_t = time.fromisoformat(p.get("end_time", "15:58"))
        if not (start_t <= now_time <= end_t):
            return None

        # Gap context: prioritize scanner mover % if available, otherwise compute from today's open vs yesterday's close
        gap_pct = ctx.mover_change_pct
        if not gap_pct:
            # Fallback gap from the RTH open vs prior RTH close; premarket
            # bars in the frame must not anchor the day open.
            today_rth, prev_rth = rth_session_bars(df)
            if not today_rth.empty and not prev_rth.empty:
                prev_close = float(prev_rth["close"].iloc[-1])
                day_open = float(today_rth["open"].iloc[0])
                if prev_close > 0:
                    gap_pct = round((day_open - prev_close) / prev_close * 100.0, 2)

        if not gap_pct:
            return None

        min_gap = p["min_gap_pct"]
        reward_risk = p["reward_risk"]
        is_gap_up = gap_pct >= min_gap
        is_gap_down = gap_pct <= -min_gap

        if not (is_gap_up or is_gap_down):
            return None

        last_row = df.iloc[-1]
        for col in ("close", "open", "vwap", "ema9", "ema20", "vol_z", "atr14"):
            if col not in last_row or pd.isna(last_row[col]):
                return None

        close_px = float(last_row["close"])
        open_px = float(last_row["open"])
        vwap = float(last_row["vwap"])
        ema9 = float(last_row["ema9"])
        ema20 = float(last_row["ema20"])
        vol_z = float(last_row["vol_z"])
        atr = float(last_row["atr14"])

        if vol_z < p["vol_z_min"]:
            return None

        # Anti-squeeze & Daily trend alignment: don't short stocks trading well above daily SMA20
        if p.get("use_daily_drift_filter", True) and ctx.daily_sma20 is not None:
            if is_gap_down and close_px > ctx.daily_sma20 * 1.02:
                return None  # fighting a strong multi-day uptrend / short squeeze
            if is_gap_up and close_px < ctx.daily_sma20 * 0.95:
                return None  # buying into a dead daily downtrend

        # =============================================================================
        # [MODIFIED 2026-11-18]: Fast Morning Macro Alignment for Gap Continuations
        # ORIGINAL INTENT: Required both spy_vwap_bias == "below" AND spy_regime == Regime.TREND_DOWN.
        # REASON FOR CHANGE: In the first 60 minutes (< 60 bars), detect_regime returns Regime.RANGE,
        # so requiring TREND_DOWN blinded gap_and_go during the critical 09:30-10:30 opening drive,
        # leading to false long entries (MARA -$132, SNAP -$250) while SPY was plunging below VWAP.
        # Intraday SPY VWAP bias provides immediate, non-lagging protection from bar 1.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Institutional Macro Alignment: Never buy long gap continuations when SPY is in confirmed downtrend below VWAP
        # if is_gap_up and getattr(ctx, "spy_vwap_bias", None) == "below" and getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN:
        #     return None
        # # Never short gap-downs when SPY is in confirmed uptrend above VWAP (short squeeze danger)
        # if is_gap_down and getattr(ctx, "spy_vwap_bias", None) == "above" and getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Institutional Macro Alignment: Never buy long gap continuations when SPY is below VWAP
        if is_gap_up and (getattr(ctx, "spy_vwap_bias", None) == "below" or getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN):
            return None
        # Never short gap-downs when SPY is above VWAP (short squeeze danger)
        if is_gap_down and (getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP):
            return None
        # =============================================================================

        # Bidirectional Anti-chase: skip gap-DOWN shorts stretched far below VWAP
        # (shorting an exhausted flush) and gap-UP longs stretched far above VWAP
        # (buying a parabolic blow-off top / bull trap into exhaustion).
        max_ext = float(p.get("max_ext_vwap_atr", 2.0) or 2.0)
        if max_ext > 0 and atr > 0:
            if is_gap_down and (vwap - close_px) / atr > max_ext:
                return None
            if is_gap_up and (close_px - vwap) / atr > max_ext:
                return None

        # =============================================================================
        # [MODIFIED 2026-10-06]: Bidirectional location floor for gap continuations
        # ORIGINAL INTENT: Only filtered gap-UP longs against session high.
        # REASON FOR CHANGE: Symmetrically prevent shorting gap-down setups that have already
        # bounced far off the session low, and reject long lower-high traps (COIN, SHOP).
        # SAFE ROLLBACK: Original long-only check preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_dist_high = float(p.get("max_dist_high_atr") or 0.0)
        # if max_dist_high > 0 and atr > 0 and is_gap_up:
        #     today_df = df[et_dates == today]
        #     if len(today_df) >= 5:
        #         day_high = float(today_df["high"].max())
        #         if (day_high - close_px) / atr > max_dist_high:
        #             return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_dist_extreme = float(p.get("max_dist_high_atr") or 0.0)
        if max_dist_extreme > 0 and atr > 0:
            today_df, _prev_rth = rth_session_bars(df)
            if len(today_df) >= 5:
                if is_gap_up:
                    day_high = float(today_df["high"].max())
                    if (day_high - close_px) / atr > max_dist_extreme:
                        return None
                elif is_gap_down:
                    day_low = float(today_df["low"].min())
                    if (close_px - day_low) / atr > max_dist_extreme:
                        return None
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket High/Low Continuation Boost
        # ORIGINAL INTENT: Confidence only evaluated volume Z-score and EMA spread.
        # REASON FOR CHANGE: Breakouts that simultaneously clear the premarket auction ceiling (PMH)
        # or floor (PML) have higher institutional follow-through.
        # SAFE ROLLBACK: Original signal emission preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # ema_spread_pct = abs(ema9 - ema20) / ema20 * 100.0 if ema20 != 0 else 0.0
        # confidence = min(0.90, 0.55 + (0.05 * max(0.0, vol_z)) + (0.05 * min(2.0, ema_spread_pct)))
        # if is_gap_up and close_px > vwap and ema9 > ema20 and close_px > open_px:
        #     stop = max(ema20 - 0.5 * atr, close_px - 1.5 * atr)
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_LONG,
        #         confidence=round(confidence, 4),
        #         strategy=self.name,
        #         reason=f"Gap up continuation breakout (vol z {vol_z:.1f})",
        #         price=close_px,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close_px + (close_px - stop) * reward_risk, 4),
        #         trail_stop_dist=round(close_px - stop, 4),
        #     )
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket High/Low Continuation Boost & Profit Target Expansion
        # ORIGINAL INTENT: Confidence only evaluated volume Z-score and EMA spread with static 2.5R target.
        # REASON FOR CHANGE: (1) Filter out overhead resistance traps where price is within 0.35 ATR of PMH.
        # (2) For unencumbered breakouts clearing PMH with heavy volume (>= 50k shares), dynamically expand
        # target to 3.5R or 4.0R so high-velocity runners generate maximum profit.
        # SAFE ROLLBACK: Original signal emission preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # pm_bonus = 0.0
        # pm_long_tag = ""
        # pm_short_tag = ""
        # if p.get("use_premarket_levels", True):
        #     if ctx.pm_high is not None and is_gap_up:
        #         if close_px >= ctx.pm_high * 0.995:
        #             pm_bonus = 0.05
        #             pm_long_tag = f" above PMH ${ctx.pm_high:.2f}"
        #     if ctx.pm_low is not None and is_gap_down:
        #         if close_px <= ctx.pm_low * 1.005:
        #             pm_bonus = 0.05
        #             pm_short_tag = f" below PML ${ctx.pm_low:.2f}"
        # 
        # ema_spread_pct = abs(ema9 - ema20) / ema20 * 100.0 if ema20 != 0 else 0.0
        # confidence = min(0.95, 0.55 + (0.05 * max(0.0, vol_z)) + (0.05 * min(2.0, ema_spread_pct)) + pm_bonus)
        # 
        # if is_gap_up and close_px > vwap and ema9 > ema20 and close_px > open_px:
        #     stop = max(ema20 - 0.5 * atr, close_px - 1.5 * atr)
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_LONG,
        #         confidence=round(confidence, 4),
        #         strategy=self.name,
        #         reason=f"Gap up continuation breakout{pm_long_tag} (vol z {vol_z:.1f})",
        #         price=close_px,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close_px + (close_px - stop) * reward_risk, 4),
        #         trail_stop_dist=round(close_px - stop, 4),
        #     )
        # 
        # if is_gap_down and close_px < vwap and ema9 < ema20 and close_px < open_px:
        #     stop = min(ema20 + 0.5 * atr, close_px + 1.5 * atr)
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_SHORT,
        #         confidence=round(confidence, 4),
        #         strategy=self.name,
        #         reason=f"Gap down continuation breakdown{pm_short_tag} (vol z {vol_z:.1f})",
        #         price=close_px,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close_px - (stop - close_px) * reward_risk, 4),
        #         trail_stop_dist=round(stop - close_px, 4),
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        pm_bonus = 0.0
        pm_long_tag = ""
        pm_short_tag = ""
        effective_rr_long = reward_risk
        effective_rr_short = reward_risk

        if p.get("use_premarket_levels", True):
            # Guard against overhead resistance trap into PMH
            if ctx.pm_high is not None and is_gap_up:
                if close_px < ctx.pm_high and (ctx.pm_high - close_px) < 0.35 * atr:
                    return None  # overhead resistance trap right under PMH
                if close_px >= ctx.pm_high * 0.995:
                    pm_bonus = 0.05
                    pm_long_tag = f" above PMH ${ctx.pm_high:.2f}"
                    # Dynamic Multi-R Expansion for high-volume catalyst runners
                    if ctx.pm_volume >= 100_000 or getattr(ctx, "mover_rvol", 1.0) >= 3.0:
                        effective_rr_long = max(effective_rr_long, 4.0)
                    elif ctx.pm_volume >= 50_000 or getattr(ctx, "mover_rvol", 1.0) >= 2.0:
                        effective_rr_long = max(effective_rr_long, 3.5)
                    else:
                        effective_rr_long = max(effective_rr_long, 3.0)

            # Guard against bounce support trap into PML
            if ctx.pm_low is not None and is_gap_down:
                if close_px > ctx.pm_low and (close_px - ctx.pm_low) < 0.35 * atr:
                    return None  # bounce support trap right above PML
                if close_px <= ctx.pm_low * 1.005:
                    pm_bonus = 0.05
                    pm_short_tag = f" below PML ${ctx.pm_low:.2f}"
                    if ctx.pm_volume >= 100_000 or getattr(ctx, "mover_rvol", 1.0) >= 3.0:
                        effective_rr_short = max(effective_rr_short, 4.0)
                    elif ctx.pm_volume >= 50_000 or getattr(ctx, "mover_rvol", 1.0) >= 2.0:
                        effective_rr_short = max(effective_rr_short, 3.5)
                    else:
                        effective_rr_short = max(effective_rr_short, 3.0)

        # Confidence scales with volume, EMA spread, and premarket auction clearance
        ema_spread_pct = abs(ema9 - ema20) / ema20 * 100.0 if ema20 != 0 else 0.0
        confidence = min(0.95, 0.55 + (0.05 * max(0.0, vol_z)) + (0.05 * min(2.0, ema_spread_pct)) + pm_bonus)

        # =============================================================================
        # [MODIFIED 2026-10-07]: Bound Stop Geometry for Penny Stocks in GapAndGo
        # ORIGINAL INTENT: stop computed from EMA20/ATR without lower bound check.
        # REASON FOR CHANGE: On microcaps, stop can drop <= 0, causing broker rejection.
        # SAFE ROLLBACK: Original signal emission preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if is_gap_up and close_px > vwap and ema9 > ema20 and close_px > open_px:
        #     stop = max(ema20 - 0.5 * atr, close_px - 1.5 * atr)
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_LONG,
        #         confidence=round(confidence, 4),
        #         strategy=self.name,
        #         reason=f"Gap up continuation breakout{pm_long_tag} (vol z {vol_z:.1f})",
        #         price=close_px,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close_px + (close_px - stop) * effective_rr_long, 4),
        #         trail_stop_dist=round(close_px - stop, 4),
        #     )
        # 
        # if is_gap_down and close_px < vwap and ema9 < ema20 and close_px < open_px:
        #     stop = min(ema20 + 0.5 * atr, close_px + 1.5 * atr)
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_SHORT,
        #         confidence=round(confidence, 4),
        #         strategy=self.name,
        #         reason=f"Gap down continuation breakdown{pm_short_tag} (vol z {vol_z:.1f})",
        #         price=close_px,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close_px - (stop - close_px) * effective_rr_short, 4),
        #         trail_stop_dist=round(stop - close_px, 4),
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if is_gap_up and close_px > vwap and ema9 > ema20 and close_px > open_px:
            is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr, OrderSide.BUY, max_stretch_atr=3.5)
            if not is_sound:
                return None
            stop = max(ema20 - 0.5 * atr, close_px - 1.5 * atr)
            if close_px < 5.0 and stop <= 0:
                stop = max(0.01, round(close_px * 0.85, 4))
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
                reason=f"Gap up continuation breakout{pm_long_tag} (vol z {vol_z:.1f})",
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(close_px + (close_px - stop) * effective_rr_long, 4),
                trail_stop_dist=round(close_px - stop, 4),
            )

        if is_gap_down and close_px < vwap and ema9 < ema20 and close_px < open_px:
            is_sound, _ = _entry_location_assessment(symbol, close_px, vwap, atr, OrderSide.SELL, max_stretch_atr=3.5)
            if not is_sound:
                return None
            stop = min(ema20 + 0.5 * atr, close_px + 1.5 * atr)
            if close_px < 5.0 and (stop - close_px) > close_px * 0.25:
                stop = round(close_px * 1.20, 4)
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
                reason=f"Gap down continuation breakdown{pm_short_tag} (vol z {vol_z:.1f})",
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(close_px - (stop - close_px) * effective_rr_short, 4),
                trail_stop_dist=round(stop - close_px, 4),
            )
        # =============================================================================

        return None
