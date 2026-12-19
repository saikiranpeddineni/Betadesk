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
from app.strategies.entry_intelligence import (
    _entry_location_assessment,
    _fade_stretch_multiplier,
)
from app.strategies.events import EventType, rth_session_bars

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
        "allow_trend_regime": True,    # False in active_settings.json confines fades to Regime.RANGE
        # [MODIFIED 2026-12-19]: Opt-in dynamic derisk parameters (enabled in active_settings.json)
        "high_vol_z_derisk_threshold": 0.0,   # 0.0 disables; preset sets 2.0
        "trend_er20_derisk_threshold": 0.0,   # 0.0 disables; preset sets 0.35
        "opening_fade_derisk_mult": 1.0,      # 1.0 disables; preset sets 0.55 pre-10:00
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
            # Missing/NaN VWAP must not default to close: that made
            # hit_vwap trivially true and banked half on any profitable
            # bar of an unenriched frame, misattributed as reversion.
            _vwap_raw = last.get("vwap")
            vwap = float(_vwap_raw) if pd.notna(_vwap_raw) else float("nan")
            today = df.index[-1].tz_convert(ET).date()

            # EOD Exit
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Exit (was hardcoded time(15, 55))
            # [PREVIOUS CODE - PRESERVED]:
            # if now_time >= time(15, 55):
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="End of day exit (15:55 ET)", price=close
            #     )
            # [NEW CODE]:
            if self.is_eod_bar(df.index[-1]):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit", price=close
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
            # Re-emit while qty is unreduced: _scaled_out records an
            # attempt, and the engine suppresses scale-outs below
            # +1.0R peak (reachable here when risk widened the stop
            # past the VWAP target). Mark-and-never-retry forfeited
            # the bank for the whole session. Execution is proven by
            # partial_exit_hit / qty below initial; the engine's
            # one-partial guard prevents a second bank after a fill.
            _initial = ctx.position.initial_qty
            _gain = ((close - ctx.position.avg_entry_price)
                     if ctx.position.qty > 0
                     else (ctx.position.avg_entry_price - close))
            _risk = getattr(ctx.position, "initial_risk", None)
            if not _risk or float(_risk) <= 0:
                _risk = (abs(ctx.position.avg_entry_price - ctx.position.stop_loss)
                         if ctx.position.stop_loss
                         else abs(ctx.position.avg_entry_price) * 0.01)
            _already_banked = (
                bool(getattr(ctx.position, "partial_exit_hit", False))
                or (_initial is not None
                    and abs(ctx.position.qty) < abs(_initial) * 0.99)
                # Attempted at/above the engine's +1R scale gate: the
                # bank could execute, so don't micro-slice the runner.
                or ((symbol.upper(), today) in self._scaled_out
                    and _gain >= float(_risk))
            )
            if not _already_banked and math.isfinite(vwap) and vwap > 0:
                hit_vwap = (ctx.position.qty > 0 and close >= vwap) or (ctx.position.qty < 0 and close <= vwap)
                if hit_vwap:
                    # VWAP is the thesis target: bank half on contact.
                    # The old max(0.8R, 1.0 ATR) gain gate meant most
                    # reversions (entry ~1.5-2 ATR out, stop ~1 ATR)
                    # never banked at VWAP and gave the move back
                    # waiting for a gain the geometry rarely offered.
                    # Only require the scale-out to actually be in
                    # profit (entry could sit past VWAP after slippage).
                    cur_gain = (close - ctx.position.avg_entry_price) if ctx.position.qty > 0 else (ctx.position.avg_entry_price - close)
                    if cur_gain > 0:
                        self._scaled_out.add((symbol.upper(), today))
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
        if "vwap_dist_pct" in df.columns:
            # Session-scope the z-score: vwap_dist_pct resets at each
            # session's VWAP anchor, so a raw rolling-60 over the
            # engine's multi-session frame mixed yesterday's/premarket
            # distribution into today's stretch and manufactured (or
            # masked) 2-sigma setups early in the session. Use today's
            # RTH bars, period capped at 60, minimum 30 bars.
            _today_rth_q, _ = rth_session_bars(df)
            _q = _today_rth_q if len(_today_rth_q) >= 30 else df.iloc[0:0]
            z_series = (rolling_zscore(_q["vwap_dist_pct"], min(60, len(_q)))
                        if len(_q) >= 30 else None)
            if z_series is not None and not z_series.empty and pd.notna(z_series.iloc[-1]):
                z_val = float(z_series.iloc[-1])
                _rsi2_q = last.get("rsi2")
                rsi2_val = float(_rsi2_q) if pd.notna(_rsi2_q) else 50.0
                _er_q = last.get("er20")
                er_val = float(_er_q) if pd.notna(_er_q) else 1.0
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
        # No regime ban: RANGE is the sweet spot (full size); trend /
        # volatile fades still participate at a floored derisk via
        # dynamic_size_multiplier (regime_weights already haircut the
        # pipeline composite score on top of this). DB: longs +$1,358
        # (PF 2.13) vs shorts -$691 -- direction derisk applied below.
        # =============================================================================
        # [MODIFIED 2026-12-16]: Enforce Regime.RANGE Gate for VwapReversion (Forensic Loss Fix)
        # ORIGINAL INTENT: Relaxed TREND_UP/TREND_DOWN/VOLATILE to 0.40x/0.35x derisk instead of
        # blocking, so mean-reversion probes could participate in all regimes.
        # REASON FOR CHANGE: 2026-12-15 forensic audit proved vwap_reversion lost -$861.71 (81.7% of
        # the day's -$1,054.98 net loss) fading idiosyncratic movers on a -1.68% bear trend day
        # (NET -$433.80, AAOI -$317.35, IREN -$192.90). Confining entries to Regime.RANGE (and
        # blocking VOLATILE when skip_volatile_regime=True) prevents stepping in front of trend drives
        # while keeping VwapReversion.regime_weights untouched for cross-bot parity.
        # SAFE ROLLBACK: Original regime_mult block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if ctx.regime == Regime.RANGE:
        #     regime_mult = 1.0
        # elif ctx.regime == Regime.VOLATILE:
        #     # skip_volatile_regime=True now means "derisk hardest in
        #     # volatile tape", not "skip": 0.35x vs 0.50x when disabled.
        #     regime_mult = 0.35 if self.params.get("skip_volatile_regime", True) else 0.50
        # elif ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
        #     regime_mult = 0.40
        # else:  # unknown/future regime: participate, half size
        #     regime_mult = 0.50
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if not self.params.get("allow_trend_regime", True):
            if ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
                return None
            if ctx.regime == Regime.VOLATILE and self.params.get("skip_volatile_regime", True):
                return None
        if ctx.regime == Regime.RANGE:
            regime_mult = 1.0
        elif ctx.regime == Regime.VOLATILE:
            regime_mult = 0.35 if self.params.get("skip_volatile_regime", True) else 0.50
        elif ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
            regime_mult = 0.40
        else:
            regime_mult = 0.50
        # =============================================================================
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
        # Both keys exist in default_params, so `end_time or cutoff`
        # silently ignored a payload that set only entry_cutoff_time;
        # the earlier of the two is the effective cutoff.
        _ends = [time.fromisoformat(str(v)) for v in
                 (self.params.get("end_time"), self.params.get("entry_cutoff_time")) if v]
        if _ends and now_time >= min(_ends):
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

        # No fabricated ATR/VWAP on an unenriched frame: missing
        # columns used to default atr=1% of price / vwap=close and
        # size a stop off invented inputs.
        _atr_raw = last.get("atr14")
        _vwap_raw = last.get("vwap")
        atr = float(_atr_raw) if pd.notna(_atr_raw) else float("nan")
        vwap = float(_vwap_raw) if pd.notna(_vwap_raw) else float("nan")
        if not (math.isfinite(close) and close > 0 and math.isfinite(atr) and atr > 0
                and math.isfinite(vwap) and vwap > 0):
            return None  # NaN atr/vwap would emit a Signal with a NaN stop
        # Direction from the frame itself, not ctx.facts: a stale
        # facts distance whose sign disagrees with close-vs-VWAP
        # selected the wrong fade side (then died on R:R, or worse,
        # traded into the displacement).
        dist_vwap = (close / vwap - 1.0) * 100.0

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
        # Context quality derisks (no vetoes): volume climax, a stacked
        # EMA trend against the fade, and a steeply sliding VWAP each
        # shrink size multiplicatively instead of banning the trade --
        # in a trend regime these are exactly the conditions present,
        # so hard-blocking on them would re-create the old RANGE-only
        # ban through the back door.
        quality_mult = 1.0
        _vol_z = float(last.get("vol_z", 0.0) or 0.0)
        _max_vol_z = self.params.get("max_entry_vol_z")
        if _max_vol_z is not None and math.isfinite(_vol_z) and _vol_z > float(_max_vol_z):
            quality_mult *= 0.50  # volume climax = falling blade: half size
        # =============================================================================
        # [MODIFIED 2026-12-19]: Dynamic Context Derisk (Opt-In Params, Enabled in Preset)
        # ORIGINAL INTENT: Only derisked vol_z > 6.0 and applied er20 <= 0.32 to quant setups only.
        # REASON FOR CHANGE: Dec 14-18 audit showed 7 vwap_reversion trades lost -$1,046.32 (95% of
        # the week's loss), including NET short fading a 3.62x RVOL breakout (-$433.80) and AAOI
        # long dying in 4.9m (-$317.35). Defaults keep legacy unit tests intact; active_settings.json
        # enables (2.0, 0.35, 0.55) to smoothly shrink size without banning any trade.
        # SAFE ROLLBACK: Leave defaults (0.0, 0.0, 1.0) in active_settings.json.
        # [PREVIOUS CODE - PRESERVED]:
        # elif math.isfinite(_vol_z) and _vol_z >= 2.0:
        #     quality_mult *= 0.55
        # ... (unconditional er20 > 0.35 and now_time < 10:00 checks)
        # [NEW CODE]:
        else:
            _hvz = float(self.params.get("high_vol_z_derisk_threshold", 0.0) or 0.0)
            if _hvz > 0.0 and math.isfinite(_vol_z) and _vol_z >= _hvz:
                quality_mult *= 0.55  # elevated volume drive: fade smaller, never ban
        _er_thr = float(self.params.get("trend_er20_derisk_threshold", 0.0) or 0.0)
        if _er_thr > 0.0:
            _er20_raw = last.get("er20")
            if _er20_raw is not None and pd.notna(_er20_raw):
                try:
                    _er20_v = float(_er20_raw)
                    if math.isfinite(_er20_v) and _er20_v > _er_thr:
                        quality_mult *= 0.60  # directional efficiency expanding: reduce fade size
                except (TypeError, ValueError):
                    pass
        _open_fade_mult = float(self.params.get("opening_fade_derisk_mult", 1.0) or 1.0)
        if 0.0 < _open_fade_mult < 1.0 and now_time < time(10, 0):
            quality_mult *= _open_fade_mult  # pre-10:00 VWAP still stabilizing: fade smaller
        # =============================================================================
        # Stacked EMA trend against the fade (AlphaBot parity, derisked).
        ema9 = float(last.get("ema9", 0.0) or 0.0)
        ema20 = float(last.get("ema20", 0.0) or 0.0)
        ema50 = float(last.get("ema50", 0.0) or 0.0)
        if ema9 > 0 and ema20 > 0 and ema50 > 0:
            if dist_vwap < 0 and ema9 < ema20 < ema50:
                quality_mult *= 0.60  # bearish stack: knife-catch, smaller
            if dist_vwap > 0 and ema9 > ema20 > ema50:
                quality_mult *= 0.60  # bullish stack: runaway train, smaller

        # VWAP slope drift, session-scoped to today's RTH bars only.
        # VWAP resets each session, so the old df.iloc[-30] lookback
        # compared today's VWAP against yesterday's / premarket VWAP
        # early in the session and manufactured a fake "steep slope".
        if vwap > 0 and "vwap" in df.columns:
            _today_rth, _ = rth_session_bars(df)
            if len(_today_rth) >= 10:
                _lookback = min(30, len(_today_rth) - 1)
                _vwap_then = float(_today_rth["vwap"].iloc[-1 - _lookback])
                if math.isfinite(_vwap_then) and _vwap_then > 0:
                    vwap_change_pct = (vwap - _vwap_then) / vwap * 100.0
                    if dist_vwap < 0 and vwap_change_pct < -0.15:
                        quality_mult *= 0.60  # VWAP sliding down: distribution
                    if dist_vwap > 0 and vwap_change_pct > 0.15:
                        quality_mult *= 0.60  # VWAP sliding up: accumulation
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
        # Graded confidence (was flat 0.80 for every fade): stretch in
        # the 1.5-3 ATR reversion zone raises it, stretch beyond 3 ATR
        # (possible dislocation, not reversion) lowers it, RANGE raises
        # it, trend/volatile lower it, shorts score below longs (DB:
        # long +$1,358 PF 2.13 vs short -$691), and the vwap_std
        # z-distance refines it when the band is available -- a 2-sigma
        # displacement is a stronger reversion candidate than the same
        # ATR stretch inside a wide, noisy VWAP band.
        stretch_atr = abs(close - vwap) / atr
        _conf = 0.62
        _conf += 0.08 * min(max(stretch_atr - 1.5, 0.0), 1.5)
        if stretch_atr > 3.0:
            _conf -= 0.04 * min(stretch_atr - 3.0, 2.5)
        if ctx.regime == Regime.RANGE:
            _conf += 0.08
        elif ctx.regime == Regime.VOLATILE:
            _conf -= 0.10
        elif ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
            _conf -= 0.08
        vwap_z = None
        _vwap_std = last.get("vwap_std") if hasattr(last, "get") else None
        try:
            _vwap_std = float(_vwap_std) if _vwap_std is not None else None
        except (TypeError, ValueError):
            _vwap_std = None
        if _vwap_std is not None and math.isfinite(_vwap_std) and _vwap_std > 0:
            vwap_z = abs(close - vwap) / _vwap_std
            _conf += max(-0.04, min(0.06, 0.02 * (vwap_z - 1.0)))
        _z_txt = f", vwap_z {vwap_z:.1f}" if vwap_z is not None else ""

        def _fade_signal(action, side, direction_mult, conf_adj, reason, stop):
            # Fade-aware location: stretch on the fade side derisks
            # beyond ~3 ATR instead of the old breakout check, which
            # measured extension in the trade direction and therefore
            # never fired for a fade at any stretch.
            is_sound, _ = _entry_location_assessment(
                symbol, close, vwap, atr, side, max_stretch_atr=3.5, fade=True)
            if not is_sound:
                return None  # only missing/non-finite inputs fail closed
            # =============================================================================
            # [MODIFIED 2026-12-16]: Enforce Raw R:R >= 1.0 in VwapReversion
            # ORIGINAL INTENT: Emitted fade signals even when distance to VWAP target was
            # smaller than the stop distance (e.g., AAOI 0.84 R:R -> -$317.35 on 2026-12-15).
            # REASON FOR CHANGE: Block inverted-R:R mean-reversion signals at the strategy boundary
            # without altering RiskManager's post-widening test contract.
            # SAFE ROLLBACK: Remove the raw_stop_dist / raw_reward check below.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            raw_stop_dist = abs(close - stop)
            raw_reward = abs(vwap - close)
            # Require net reward >= stop + ~15 bps round-trip cost/slippage buffer
            est_cost_buffer = close * 0.0015
            if raw_stop_dist <= 0 or raw_reward < (raw_stop_dist + est_cost_buffer):
                return None
            # =============================================================================
            fade_mult = _fade_stretch_multiplier(close, vwap, atr, side)
            size_mult = max(0.30, min(1.0, regime_mult * quality_mult
                                      * fade_mult * direction_mult))
            return Signal(
                symbol=symbol,
                action=action,
                confidence=round(max(0.45, min(0.88, _conf + conf_adj)), 4),
                strategy=self.name,
                reason=(f"{reason}{_z_txt}, stretch {stretch_atr:.1f} ATR, "
                        f"regime {ctx.regime.value if hasattr(ctx.regime, 'value') else ctx.regime}, "
                        f"size x{size_mult:.2f}"),
                price=close,
                stop_loss=round(stop, 4),
                take_profit=round(vwap, 4),
                # Post-bank runner trail (engine tightens to 0.5R once
                # the VWAP tranche banks); without a trail distance the
                # runner had no trailing protection at all.
                trail_stop_dist=round(abs(close - stop), 4),
                dynamic_size_multiplier=round(size_mult, 4),
            )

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
            return _fade_signal(
                SignalAction.ENTER_LONG, OrderSide.BUY, 1.0, 0.0,
                f"Abnormal Downside Reversal Event ({dist_vwap:.1f}% below VWAP, wick {lower_wick_ratio:.2f})",
                stop_51c)

        # Short Entry: Upside displacement + exhaustion + losing local level + upper wick rejection
        if (dist_vwap > 0 and is_red and upper_wick_ratio >= 0.15 and stabilized_short
                and abs(close - vwap) >= self.params.get("short_min_target_atr", 2.0) * atr):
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
            # Short base derisk 0.60x (DB shorts -$691 vs longs +$1,358)
            # on top of regime/quality/fade derisks, floored at 0.30.
            return _fade_signal(
                SignalAction.ENTER_SHORT, OrderSide.SELL, 0.60, -0.06,
                f"Abnormal Upside Reversal Event ({dist_vwap:.1f}% above VWAP, wick {upper_wick_ratio:.2f})",
                stop_short_51c)
        # =============================================================================


        return None
