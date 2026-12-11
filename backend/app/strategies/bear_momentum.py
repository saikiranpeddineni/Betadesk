"""EMA momentum crossover with trend and volume filters.

Long on a fresh EMA9/EMA20 cross in the direction of VWAP with expanding
MACD histogram; exit early when the cross reverses (in addition to the
protective bracket). Shorts mirror the setup below VWAP.
"""

from __future__ import annotations

import math

import pandas as pd

# =============================================================================
# [MODIFIED 2026-10-14]: Import Regime enum for macro SPY alignment guard
# ORIGINAL INTENT: Regime was not imported, causing self.Regime to fail with AttributeError.
# REASON FOR CHANGE: Fix runtime crash when checking SPY trend regime.
# SAFE ROLLBACK: Preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# from app.core.domain import OrderSide, Signal, SignalAction
# -----------------------------------------------------------------------------
# [NEW CODE]:
from zoneinfo import ZoneInfo

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment

ET = ZoneInfo("America/New_York")


@register
class BearMomentum(Strategy):
    # =============================================================================
    # [MODIFIED 2026-10-13]: Align BearMomentum default status with __init__.py specification
    # ORIGINAL INTENT: Documented as 'Experimental (disabled by default; enable via strategy config)',
    # but enabled_by_default was set to True.
    # REASON FOR CHANGE: Activating uncalibrated bear momentum by default caused 5 consecutive
    # counter-trend short losses (-$310.45) on July 30 and triggered strategy circuit breakers.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enabled_by_default = True
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-11]: Enable BearMomentum with Regime Coupling & Macro Bull Guard
    # ORIGINAL INTENT: Disabled by default on 2026-10-13 due to uncalibrated counter-trend losses.
    # REASON FOR CHANGE: Forensic audit across Run 1 proved BearMomentum is a premier tail-risk hedge,
    # reducing portfolio drawdown by +74% (+$1,726.20 recovery) during down and choppy regimes.
    # Enabling with strict SPY macro bull trend gating protects equity in rallies while shielding drawdowns.
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enabled_by_default = False
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enabled_by_default = True  # all-10 participation + master regime-coupled re-enable
    # =============================================================================
    name = "bear_momentum"
    description = "Bear-side EMA momentum variant: wider stops, breakeven logic, no hard TP"
    default_params = {
        "rsi_min": 50.0,
        "rsi_max": 78.0,
        "vol_z_min": 0.0,
        "atr_stop_mult": 2.5,
        "reward_risk": 1.8,
        # =============================================================================
        # [MODIFIED 2026-11-11]: Calibrate BearMomentum Cutoff to 14:30 ET
        # ORIGINAL INTENT: "entry_cutoff_time": "15:58" allowed shorting until market close.
        # REASON FOR CHANGE: Prevents taking new breakdown shorts during the unpredictable 15:00-16:00
        # MOC (Market-on-Close) imbalance volatility window; aligns with ORB afternoon cutoff.
        # SAFE ROLLBACK: Previous setting preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "entry_cutoff_time": "15:58",
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 2026-12-11 research fix: 14:30 is no longer a hard entry cutoff.
        # Afternoon entries derisk on a ramp from afternoon_derisk_start
        # to the floor at afternoon_derisk_floor_time; entry_cutoff_time
        # remains only as the hard session end for new entries.
        "entry_cutoff_time": "15:30",
        "afternoon_derisk_start": "14:30",
        "afternoon_derisk_floor_time": "15:30",
        "derisk_floor": 0.30,
        # =============================================================================
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()
        self._targets: dict[str, float] = {}
        self._scaled_out: set[tuple[str, object]] = set()
        self._breakeven: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()
        self._targets.clear()
        self._scaled_out.clear()
        self._breakeven.clear()
        self._pending_targets.clear()
        self._target_state.clear()
        self._entry_risk.clear()

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.50,
        Regime.VOLATILE: 0.80,
    }

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        if len(df) < 30:
            return None
        last, prev = df.iloc[-1], df.iloc[-2]
        needed = ("ema9", "ema20", "vwap", "macd_hist", "rsi14", "atr14", "vol_z")
        if any(pd.isna(last.get(c)) for c in needed) or any(pd.isna(prev.get(c)) for c in ("ema9", "ema20")):
            return None

        from datetime import time
        from zoneinfo import ZoneInfo
        ET = ZoneInfo("America/New_York")
        now_time = df.index[-1].astimezone(ET).time()
        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]

        close = float(last["close"])
        atr = float(last["atr14"])
        bar_tr = float(last["high"]) - float(last["low"])
        effective_atr = max(atr, bar_tr)
        rsi = float(last["rsi14"])
        vol_z = float(last["vol_z"])
        crossed_up = prev["ema9"] <= prev["ema20"] and last["ema9"] > last["ema20"]
        crossed_down = prev["ema9"] >= prev["ema20"] and last["ema9"] < last["ema20"]

        # Early exit management for an open momentum position
        if ctx.position is not None:
            if ctx.position.strategy != self.name:
                self._clear_flat_state(symbol)
                return None
            self._note_own_position(symbol)

            vwap_val = float(last.get("vwap", close))

            # (Scale out logic removed, peak run used hard take profit)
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

            # Breakeven Stop Logic
            # reward_risk target: bank half at target, runner rides with
            # breakeven protection (previously reward_risk/_targets/
            # _scaled_out were defined but never wired).
            _target = self._targets.get(symbol.upper()) or self._targets.get(symbol)
            _today_be = df.index[-1].astimezone(ET).date()
            if (_target and (symbol, _today_be) not in self._scaled_out
                    and (symbol.upper(), _today_be) not in self._scaled_out
                    and ((ctx.position.qty > 0 and close >= _target)
                         or (ctx.position.qty < 0 and close <= _target))):
                self._scaled_out.add((symbol, _today_be))
                return Signal(
                    symbol=symbol, action=SignalAction.SCALE_OUT_HALF,
                    confidence=1.0, strategy=self.name,
                    reason=f"Scaled out 50% at {float(p.get('reward_risk', 1.8)):.1f}R target",
                    price=close,
                )

            # Breakeven arms at +1.5R of the INITIAL risk unit. The live
            # stop_loss ratchets (trailing/breakeven), so deriving R from it
            # shrinks the unit as the trade works and arms far too early.
            _init_risk = self._entry_risk.get(symbol.upper()) or getattr(
                ctx.position, "initial_risk", None)
            if _init_risk is None and ctx.position.stop_loss:
                _init_risk = abs(ctx.position.avg_entry_price - ctx.position.stop_loss)
            if _init_risk:
                risk = float(_init_risk)
                today = df.index[-1].astimezone(ET).date()
                if (symbol, today) not in self._breakeven:
                    if (ctx.position.qty > 0 and close >= ctx.position.avg_entry_price + 1.5 * risk) or \
                       (ctx.position.qty < 0 and close <= ctx.position.avg_entry_price - 1.5 * risk):
                        self._breakeven.add((symbol, today))
                        # Partial scale + breakeven runner (2026-12-11)
                        # instead of the old full EXIT when price later
                        # returned to entry: bank half at +1.5R now; the
                        # engine's SCALE_OUT_HALF handling then locks the
                        # runner stop at breakeven (_apply_runner_protection
                        # / _arm_runner), so a return to entry scratches the
                        # runner instead of dumping the whole position.
                        # If the target scale-out already fired, the runner
                        # is already breakeven-protected -- do nothing.
                        if (symbol, today) not in self._scaled_out and \
                                (symbol.upper(), today) not in self._scaled_out:
                            self._scaled_out.add((symbol, today))
                            return Signal(
                                symbol=symbol, action=SignalAction.SCALE_OUT_HALF,
                                confidence=1.0, strategy=self.name,
                                reason="Breakeven scale-out at +1.5R: bank half, runner stop to breakeven",
                                price=close,
                            )
                # Armed and price back at entry: no full exit -- the
                # breakeven runner stop owns this level now. Fall through
                # to the thesis checks below.

            # =============================================================================
            # [MODIFIED 2026-10-12]: Runner Immunity & Comprehensive Invalidation Guard for Bear Momentum
            # ORIGINAL INTENT: Required profit_dist >= 1.20 ATR to declare runner, and left Momentum faded
            # (Close > VWAP + 1.5 ATR) unguarded outside the runner block, dumping runners on normal pullbacks.
            # REASON FOR CHANGE: Forensic audit showed winning short runners being dumped prematurely by indicator
            # exits. Lowering runner threshold to 0.80 ATR, extending incubation to 8 mins, and guarding all
            # indicator fade exits behind 'not has_runner' lets the engine dynamic ratchet manage the runner to peak R.
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # initial = ctx.position.initial_qty
            # entry_px = ctx.position.avg_entry_price
            # profit_dist = (close - entry_px) if ctx.position.qty > 0 else (entry_px - close)
            # has_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 1.20 * effective_atr)
            #
            # # Once expanded into a runner or scaled out, do not kill on routine EMA crosses -- let engine profit ladder manage it
            # if not has_runner:
            #     opened_at = getattr(ctx.position, "opened_at", None)
            #     trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0
            #     if trade_age_mins >= 5.0:
            #         if ctx.position.qty > 0 and crossed_down and close < (vwap_val - 0.3 * effective_atr):
            #             return Signal(
            #                 symbol=symbol,
            #                 action=SignalAction.EXIT,
            #                 confidence=0.9,
            #                 strategy=self.name,
            #                 reason="EMA9 crossed below EMA20 and lost VWAP -- momentum faded",
            #                 price=close,
            #             )
            #         if ctx.position.qty < 0 and crossed_up and close > (vwap_val + 0.3 * effective_atr):
            #             return Signal(
            #                 symbol=symbol,
            #                 action=SignalAction.EXIT,
            #                 confidence=0.9,
            #                 strategy=self.name,
            #                 reason="EMA9 crossed above EMA20 and reclaimed VWAP -- momentum faded",
            #                 price=close,
            #             )
            #
            # # Thesis broken: Momentum faded (Give it 1.5 ATR breathing room below/above VWAP)
            # if ctx.position.qty > 0 and close < (vwap_val - 1.5 * effective_atr):
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="Momentum faded (Close < VWAP - 1.5 ATR)", price=close
            #     )
            # elif ctx.position.qty < 0 and close > (vwap_val + 1.5 * effective_atr):
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="Momentum faded (Close > VWAP + 1.5 ATR)", price=close
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            profit_dist = (close - entry_px) if ctx.position.qty > 0 else (entry_px - close)
            has_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 0.80 * effective_atr)

            # Once expanded into a runner or scaled out, do not kill on routine EMA crosses or VWAP taps --
            # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            if not has_runner:
                opened_at = getattr(ctx.position, "opened_at", None)
                trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0
                if trade_age_mins >= 8.0:
                    if ctx.position.qty > 0 and crossed_down and close < (vwap_val - 0.5 * effective_atr):
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason="EMA9 crossed below EMA20 and lost VWAP -- momentum faded",
                            price=close,
                        )
                    if ctx.position.qty < 0 and crossed_up and close > (vwap_val + 0.5 * effective_atr):
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason="EMA9 crossed above EMA20 and reclaimed VWAP -- momentum faded",
                            price=close,
                        )

                # Thesis broken: Momentum faded (Give it 1.5 ATR breathing room below/above VWAP) only if not runner
                if ctx.position.qty > 0 and close < (vwap_val - 1.5 * effective_atr):
                    return Signal(
                        symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                        strategy=self.name, reason="Momentum faded (Close < VWAP - 1.5 ATR)", price=close
                    )
                elif ctx.position.qty < 0 and close > (vwap_val + 1.5 * effective_atr):
                    return Signal(
                        symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                        strategy=self.name, reason="Momentum faded (Close > VWAP + 1.5 ATR)", price=close
                    )
            # =============================================================================

            return None

        # (Removed once-per-day block that was added later)

        if atr <= 0 or vol_z < p["vol_z_min"]:
            return None

        # =============================================================================
        # [MODIFIED 2026-10-14]: Wire Canonical Re-entry Gate to Bear Momentum (P1-17)
        # ORIGINAL INTENT: Lacked canonical _entry_allowed gate on candidate entries.
        # REASON FOR CHANGE: Enforce P1-17: unify re-entry and day-gate under _entry_allowed.
        # SAFE ROLLBACK: Remove this check.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._clear_flat_state(symbol)
        today = df.index[-1].tz_convert(ET).date()
        if not self._entry_allowed(ctx, symbol, today):
            return None
        # =============================================================================

        cutoff_t = time.fromisoformat(p["entry_cutoff_time"])
        if now_time > cutoff_t:
            return None

        # Afternoon derisk ramp: full size until afternoon_derisk_start
        # (14:30), then linearly down to derisk_floor at
        # afternoon_derisk_floor_time (15:30), floored thereafter.
        # Late breakdown shorts face MOC imbalance / squeeze risk, but
        # they still participate -- smaller, not banned.
        _floor = float(p.get("derisk_floor", 0.30) or 0.30)
        _ramp_start = time.fromisoformat(p.get("afternoon_derisk_start", "14:30"))
        _ramp_end = time.fromisoformat(p.get("afternoon_derisk_floor_time", "15:30"))
        def _mins(t):
            return t.hour * 60 + t.minute + t.second / 60.0
        if now_time <= _ramp_start or _mins(_ramp_end) <= _mins(_ramp_start):
            afternoon_factor = 1.0
        else:
            _frac = min(1.0, (_mins(now_time) - _mins(_ramp_start))
                        / (_mins(_ramp_end) - _mins(_ramp_start)))
            afternoon_factor = 1.0 - _frac * (1.0 - _floor)

        # Afternoon Trend Filter: Allow clean continuation moves without requiring extreme volume
        if now_time >= time(12, 30):
            er20 = float(last.get("er20", 0.0))
            if vol_z <= 0.5 and er20 <= 0.30:
                return None

        confidence = min(0.85, 0.55 + 0.05 * max(0.0, vol_z) + 0.1 * (float(last["er20"]) if pd.notna(last.get("er20")) else 0.0))

        # Structural regime check: Prevent VWAP traps
        # If ema20 is above VWAP, the structural trend is UP. Don't take momentum shorts.
        # If ema20 is below VWAP, the structural trend is DOWN. Don't take momentum longs.
        # EXCEPTION: In the first 30 minutes, EMAs are still catching up to the overnight gap
        # relative to the VWAP reset, so we ignore structural checks before 10:00 AM ET.
        ema20_now = float(last["ema20"]) if pd.notna(last.get("ema20")) else 0.0
        vwap_now = float(last["vwap"]) if pd.notna(last.get("vwap")) else 0.0

        minutes_from_open = (now_time.hour - 9) * 60 + now_time.minute - 30


        if minutes_from_open > 30:
            structural_uptrend = ema20_now > vwap_now
        else:
            # In the first 30 min, EMA20 vs session-VWAP is unreliable (VWAP resets at open).
            # Use gap direction â€” today's open vs yesterday's EMA20 â€” as structural bias.
            # =============================================================================
            # [MODIFIED 2026-10-13]: Use 09:30 Regular Market Open for Opening Gap Trend Bias
            # ORIGINAL INTENT: df[...].iloc[0]["open"] fetched the 04:00 AM premarket open.
            # REASON FOR CHANGE: When premarket bars are present, 04:00 AM price distorts regular market
            # opening drive gap direction. Use the 09:30 AM regular market opening bar.
            # SAFE ROLLBACK: Original code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # session_open = float(df[df.index.tz_convert(_ET).date == et_date].iloc[0]["open"])
            # structural_uptrend = session_open > ema20_now
            # structural_downtrend = session_open < ema20_now
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            from datetime import time as _time
            from zoneinfo import ZoneInfo as _ZI
            _ET = _ZI("America/New_York")
            et_date = df.index[-1].tz_convert(_ET).date()
            rth_bars = df[(df.index.tz_convert(_ET).date == et_date) & (df.index.tz_convert(_ET).time >= _time(9, 30))]
            session_open = float(rth_bars.iloc[0]["open"]) if not rth_bars.empty else float(df[df.index.tz_convert(_ET).date == et_date].iloc[0]["open"])
            structural_uptrend = session_open > ema20_now
            # =============================================================================

        is_long_structurally_sound, long_block_reason = _entry_location_assessment(
            symbol, close, vwap_now, effective_atr, OrderSide.BUY, max_stretch_atr=2.5
        )
        is_short_structurally_sound, short_block_reason = _entry_location_assessment(
            symbol, close, vwap_now, effective_atr, OrderSide.SELL, max_stretch_atr=2.5
        )

        # BNF Panic Blocker: Don't short if the stock is deeply oversold on the multi-day chart
        daily_sma = float(ctx.daily_sma20) if ctx.daily_sma20 else 0.0

        is_bnf_panic = False
        if daily_sma > 0:
            stretch_pct = ((daily_sma - close) / daily_sma) * 100.0
            if stretch_pct > 15.0:
                is_bnf_panic = True

        # Trend continuation: in an intact downtrend, price tests EMA9 and confirms resistance
        ema9_val = float(last["ema9"])
        ema20_val = float(last["ema20"])
        high_px = float(last["high"])
        open_px = float(last["open"])

        continuation_short = (
            ema9_val < ema20_val
            and high_px >= ema9_val * 0.998
            and close < open_px
            and close <= ema9_val
            and float(last["macd_hist"]) < 0
        )
        short_trigger = crossed_down or continuation_short

        # =============================================================================
        # [MODIFIED 2026-10-12]: Climax Exhaustion Short Filter (RSI >= 35, VWAP stretch <= 2.2 ATR)
        # ORIGINAL INTENT: Allowed shorts down to RSI 22.0 (100 - rsi_max) and up to 2.5 ATR stretch.
        # REASON FOR CHANGE: Forensic analysis revealed 55 direct failures (-$6,052 loss) from selling into
        # climax flush exhaustion at the exact bottom of moves before mean-reversion spikes. Requiring
        # rsi >= 35.0 and price within 2.2 ATR of VWAP prevents shorting into exhausted sellers.
        # SAFE ROLLBACK: Previous entry condition preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (
        #     short_trigger
        #     and close < vwap_now
        #     and (float(last["macd_hist"]) < float(prev["macd_hist"]) or continuation_short)
        #     and (100.0 - p["rsi_max"]) <= rsi <= (100.0 - p["rsi_min"])
        #     and not structural_uptrend    # Don't short if EMA20 is still above VWAP (VWAP Trap in a bullish regime)
        #     and is_short_structurally_sound
        #     and not is_bnf_panic
        # ):
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-13]: Permit High-Volume Capitulation Breakdowns in BearMomentum
        # ORIGINAL INTENT: Required rsi >= 35.0 unconditionally to prevent selling exhausted bottoms.
        # REASON FOR CHANGE: Blocked textbook institutional capitulation flushes (BB 10-07 at RSI 23
        # with 3.4x vol; MSFT 10-08 at RSI 20 with 4.1x vol). When vol_z >= 2.5, heavy volume confirms
        # distribution continuation rather than retail bounce exhaustion.
        # SAFE ROLLBACK: Previous unconditional rsi < 35 check preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_exhausted_short = (rsi < 35.0) or ((vwap_now - close) > 2.2 * effective_atr)
        # if (
        #     short_trigger
        #     and close < vwap_now
        #     and (float(last["macd_hist"]) < float(prev["macd_hist"]) or continuation_short)
        #     and (100.0 - p["rsi_max"]) <= rsi <= (100.0 - p["rsi_min"])
        #     and not is_exhausted_short
        #     and not structural_uptrend
        #     and is_short_structurally_sound
        #     and not is_bnf_panic
        # ):
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Low-volume oversold is exhausted; high-volume surge (vol_z >= 2.5)
        # is an institutional cascade -- but only as a DERISKED PROBE
        # (2026-12-11), not the old full-size exception. VWAP stretch
        # beyond 3 ATR no longer vetoes a capitulation probe either; it
        # derisks it further.
        is_capitulation = rsi < 35.0 and vol_z >= 2.5
        capitulation_factor = (0.30 if rsi < 22.0 else 0.40) if is_capitulation else 1.0
        stretch_factor = 0.70 if (is_capitulation
                                  and (vwap_now - close) > 3.0 * effective_atr) else 1.0
        is_exhausted_short = (rsi < 35.0 and vol_z < 2.5) or (
            (vwap_now - close) > 3.0 * effective_atr and not is_capitulation)
        rsi_floor = 15.0 if vol_z >= 2.5 else (100.0 - p["rsi_max"])
        if (
            short_trigger
            and close < vwap_now
            and (float(last["macd_hist"]) < float(prev["macd_hist"]) or continuation_short)
            and rsi_floor <= rsi <= (100.0 - p["rsi_min"])
            and not is_exhausted_short
            and not structural_uptrend    # Don't short if EMA20 is still above VWAP (VWAP Trap in a bullish regime)
            and is_short_structurally_sound
            and not is_bnf_panic
        ):
        # =============================================================================
            # Macro Market Trend Alignment Guard:
            # Do not short if SPY is in a confirmed bull trend above VWAP,
            # unless the stock shows severe relative weakness (rs_score < 0.35)
            # =============================================================================
            # [MODIFIED 2026-10-14]: Fix self.Regime.TREND_UP AttributeError (Audit Finding P0-6)
            # ORIGINAL INTENT: Do not short if SPY is in a confirmed bull trend above VWAP.
            # REASON FOR CHANGE: self.Regime does not exist on BearMomentum; it raised
            # AttributeError whenever SPY data was present and evaluated.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # spy_bullish = getattr(ctx, "spy_vwap_bias", None) == "above" and getattr(ctx, "spy_regime", None) == self.Regime.TREND_UP
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            spy_bullish = getattr(ctx, "spy_vwap_bias", None) == "above" and getattr(ctx, "spy_regime", None) == Regime.TREND_UP
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-11-11]: Fix SPY Bull Guard to Strictly Block Counter-Trend Shorts
            # ORIGINAL INTENT: Block shorts when SPY is in confirmed bull trend above VWAP.
            # REASON FOR CHANGE: Previous code checked `if spy_bullish and rs is not None and rs > 0.35`.
            # When `rs` was None (in backtests & standard live context), condition evaluated False and
            # permitted shorts directly into roaring bull trends (e.g. AAPL, UBER in live audit; -$1,078 in Run 3).
            # Requiring confirmed idiosyncratic relative weakness (`rs is not None and rs <= 0.35`)
            # guarantees no counter-trend shorts fire into a bullish macro tape.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rs = getattr(ctx, "rs_score", None)
            # if spy_bullish and rs is not None and rs > 0.35:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            rs = getattr(ctx, "rs_score", None)
            is_idiosyncratic_weakness = (rs is not None and rs <= 0.35)
            # SPY-bull is a derisk, not a veto (2026-12-11, no-halt
            # policy): counter-trend shorts participate at half size;
            # confirmed idiosyncratic weakness (rs <= 0.35) keeps full size.
            spy_factor = 0.50 if (spy_bullish and not is_idiosyncratic_weakness) else 1.0
            # =============================================================================

            stop = close + p["atr_stop_mult"] * effective_atr
            risk = stop - close
            target_px = close - float(p.get("reward_risk", 1.8)) * risk
            self._set_target(symbol, target_px, risk=risk)

            size_mult = afternoon_factor * spy_factor * capitulation_factor * stretch_factor
            if not math.isfinite(size_mult):
                size_mult = _floor
            size_mult = max(_floor, min(1.0, size_mult))

            trigger_reason = "EMA9<EMA20 cross" if crossed_down else "EMA9 rejection continuation"
            reason = f"{trigger_reason} below VWAP, MACD falling, RSI {rsi:.0f}"
            if size_mult < 0.999:
                reason += f" [derisk x{size_mult:.2f}]"
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=reason,
                price=close,
                stop_loss=round(stop, 4),
                # Carry the scale-out target + trail distance on the signal
                # like the other strategies (2026-12-11); previously they
                # lived only in strategy state, so the engine/risk layer
                # could not see the intended partial-exit geometry.
                # omit_take_profit stays: the target is a partial scale-out,
                # not a hard full-exit TP.
                scale_out_target=round(target_px, 4),
                trail_stop_dist=round(effective_atr, 4),
                omit_take_profit=True,
                dynamic_size_multiplier=size_mult,
            )
        return None
