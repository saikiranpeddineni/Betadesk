"""EMA momentum crossover with trend and volume filters.

Long on a fresh EMA9/EMA20 cross in the direction of VWAP with expanding
MACD histogram; exit early when the cross reverses (in addition to the
protective bracket). Shorts mirror the setup below VWAP.
"""

from __future__ import annotations

import math
from datetime import datetime, time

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
        # [MODIFIED 2026-12-18]: Opt-in counter-SPY, above-open & 10:00-10:30 ET reversal guards
        # ORIGINAL INTENT: BearMomentum had no preset switches for counter-SPY, green-stock,
        # or 10:00-10:30 ET AM reversal windows.
        # REASON FOR CHANGE: Add skip_10am_reversal=False alongside prior 2026-12-18 opt-in flags.
        # SAFE ROLLBACK: Leave defaults False/None; prior lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "block_counter_spy_vwap": False,
        # "block_short_above_open_pct": None,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "block_counter_spy_vwap": False,
        "block_short_above_open_pct": None,
        "skip_10am_reversal": False,
        # =============================================================================
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # Base clamps only reward_risk/entry_cutoff_time. Bound the rest:
        # atr_stop_mult<=0 emits a wrong-side stop, derisk_floor>1
        # inflates size, inverted RSI band starves the strategy.
        _bounds = {"rsi_min": (0.0, 90.0), "rsi_max": (10.0, 100.0),
                   "vol_z_min": (-3.0, 5.0), "atr_stop_mult": (0.5, 4.0),
                   "reward_risk": (1.2, 5.0), "derisk_floor": (0.05, 1.0)}
        for _k, (_lo, _hi) in _bounds.items():
            _v = self.params.get(_k)
            if _v is not None:
                self.params[_k] = max(_lo, min(_hi, float(_v)))
        if self.params["rsi_max"] <= self.params["rsi_min"]:
            self.params["rsi_min"] = self.default_params["rsi_min"]
            self.params["rsi_max"] = self.default_params["rsi_max"]
        # afternoon_derisk_* are NOT in base._TIME_PARAM_KEYS, so an
        # invalid time string in a DB payload passed validation and then
        # raised in on_bar on every entry bar (engine swallowed it:
        # bear entries silently dead). Validate here, fall back to defaults.
        for _k in ("afternoon_derisk_start", "afternoon_derisk_floor_time"):
            try:
                time.fromisoformat(str(self.params.get(_k)))
            except (TypeError, ValueError):
                self.params[_k] = self.default_params[_k]
        if (time.fromisoformat(str(self.params["afternoon_derisk_floor_time"]))
                <= time.fromisoformat(str(self.params["afternoon_derisk_start"]))):
            self.params["afternoon_derisk_start"] = self.default_params["afternoon_derisk_start"]
            self.params["afternoon_derisk_floor_time"] = self.default_params["afternoon_derisk_floor_time"]
        self._traded: set[tuple[str, object]] = set()
        self._targets: dict[str, float] = {}
        self._scaled_out: set[tuple[str, object]] = set()
        self._breakeven: set[tuple[str, object]] = set()
        self._max_qty_seen: dict[str, float] = {}
        self._pos_first_seen: dict[str, datetime] = {}
        self._scale_emit_bar: dict[str, object] = {}
        self._last_emit: dict[str, object] = {}

    def reset(self) -> None:
        self._traded.clear()
        self._targets.clear()
        self._scaled_out.clear()
        self._breakeven.clear()
        self._last_emit.clear()
        self._pending_targets.clear()
        self._target_state.clear()
        self._entry_risk.clear()
        self._max_qty_seen.clear()
        self._pos_first_seen.clear()
        self._scale_emit_bar.clear()

    def _clear_own_state(self, symbol: str) -> None:
        self._clear_flat_state(symbol)
        for _d in (self._max_qty_seen, self._pos_first_seen,
                   self._scale_emit_bar):
            _d.pop(symbol.upper(), None)
            _d.pop(symbol, None)

    def _note_qty(self, symbol: str, qty: float,
                  initial: float | None) -> bool:
        """True if already reduced by an engine/broker partial (predicted-
        peak tranche, bank-1R, decay harvest). Engine initial_qty is the
        lot's CURRENT qty, so qty<initial_qty misses reductions."""
        sym = symbol.upper()
        seen = self._max_qty_seen.get(sym, 0.0)
        ref = max(seen, abs(initial) if initial else 0.0)
        reduced = ref > 0 and abs(qty) < ref * 0.99
        self._max_qty_seen[sym] = max(seen, abs(qty))
        return reduced

    def _age_mins(self, ctx: StrategyContext, symbol: str) -> float:
        """Age robust to bogus opened_at (rebuilt Alpaca positions get
        opened_at=now every call -> age pinned ~0; future opened_at must
        not bypass incubation). First-seen time is the floor."""
        sym = symbol.upper()
        now = ctx.now
        if now.tzinfo is None:
            now = now.replace(tzinfo=ET)
        first = self._pos_first_seen.setdefault(sym, now)
        start = first
        opened = getattr(ctx.position, "opened_at", None)
        if isinstance(opened, datetime):
            # opened_at >1 day in the future is a default/replay-clock
            # artifact, not clock skew: age unknown, do not pin at 0.
            _op = opened if opened.tzinfo else opened.replace(tzinfo=ET)
            if (_op - now).total_seconds() > 86400:
                return 999.0
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=ET)
            start = min(start, opened)
        return max(0.0, (now - start).total_seconds() / 60.0)

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.50,
        Regime.VOLATILE: 0.80,
    }

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        sym = symbol.upper()
        _pos = ctx.position
        _own = _pos is not None and _pos.qty != 0 and _pos.strategy == self.name
        if not _own:
            # Clear stale per-trade state even on short/NaN frames (the old
            # len/NaN/atr guards returned before _clear_flat_state).
            self._clear_own_state(symbol)
            if _pos is not None and _pos.qty != 0:
                return None
        if df is None or len(df) == 0 or not isinstance(df.index, pd.DatetimeIndex):
            return None
        if df.index.tz is None:
            df = df.copy()
            df.index = df.index.tz_localize(ET)
        last = df.iloc[-1]
        prev = df.iloc[-2] if len(df) >= 2 else last

        def _fin(col, row=last):
            try:
                v = float(row.get(col))
            except (TypeError, ValueError):
                return None
            return v if math.isfinite(v) else None

        now_time = df.index[-1].astimezone(ET).time()
        today = df.index[-1].tz_convert(ET).date()
        close = _fin("close")
        if close is None or close <= 0:
            close = float(_pos.market_price) if (
                _own and math.isfinite(float(_pos.market_price or 0))
                and float(_pos.market_price or 0) > 0) else None
            if close is None:
                return None
        atr = _fin("atr14") or 0.0
        _hi, _lo = _fin("high"), _fin("low")
        bar_tr = (_hi - _lo) if (_hi is not None and _lo is not None
                                 and _hi >= _lo) else 0.0
        effective_atr = max(atr, bar_tr) or close * 0.01
        rsi = _fin("rsi14") or 0.0
        vol_z = _fin("vol_z") or 0.0
        _e9, _e20 = _fin("ema9"), _fin("ema20")
        _p9, _p20 = _fin("ema9", prev), _fin("ema20", prev)
        crossed_up = (None not in (_e9, _e20, _p9, _p20)
                      and _p9 <= _p20 and _e9 > _e20)
        crossed_down = (None not in (_e9, _e20, _p9, _p20)
                        and _p9 >= _p20 and _e9 < _e20)

        # Exit management runs even on short/NaN-indicator frames.
        if _own:
            self._note_own_position(symbol)
            already_reduced = self._note_qty(
                symbol, ctx.position.qty, ctx.position.initial_qty)
            vwap_val = _fin("vwap")
            if vwap_val is None or vwap_val <= 0:
                vwap_val = close
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Exit (was hardcoded time(15, 55))
            # [PREVIOUS CODE - PRESERVED]:
            # if now_time >= time(15, 55):
            #     return Signal(
            #         symbol=symbol,
            #         action=SignalAction.EXIT,
            #         confidence=1.0,
            #         strategy=self.name,
            #         reason="End of day exit (15:55 ET)",
            #         price=close,
            #     )
            # [NEW CODE]:
            if self.is_eod_bar(df.index[-1]):
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason="End of day exit",
                    price=close,
                )

            # Breakeven Stop Logic
            # reward_risk target: bank half at target, runner rides with
            # breakeven protection (previously reward_risk/_targets/
            # _scaled_out were defined but never wired).
            # Retry on a later bar if the engine suppressed the scale-out
            # (peak<1R/Gemini veto/resize fail); never re-bank once qty
            # actually dropped (engine tranche/bank-1R already banked).
            _target = self._targets.get(sym) or self._targets.get(symbol)
            _today_be = today
            if (_target and not already_reduced
                    and self._scale_emit_bar.get(sym) != df.index[-1]
                    and ((ctx.position.qty > 0 and close >= _target)
                         or (ctx.position.qty < 0 and close <= _target))):
                self._scale_emit_bar[sym] = df.index[-1]
                self._scaled_out.add((sym, _today_be))
                return Signal(
                    symbol=symbol, action=SignalAction.SCALE_OUT_HALF,
                    confidence=1.0, strategy=self.name,
                    reason=f"Scaled out 50% at {float(p.get('reward_risk', 1.8)):.1f}R target",
                    price=close,
                )

            # Breakeven arms at +1.5R of the INITIAL risk unit. The live
            # stop_loss ratchets (trailing/breakeven), so deriving R from it
            # shrinks the unit as the trade works and arms far too early.
            _init_risk = self._entry_risk.get(sym) or getattr(
                ctx.position, "initial_risk", None)
            if _init_risk is None and ctx.position.stop_loss:
                _init_risk = abs(ctx.position.avg_entry_price - ctx.position.stop_loss)
            if _init_risk and math.isfinite(float(_init_risk)) and float(_init_risk) > 0:
                risk = float(_init_risk)
                if not already_reduced:
                    if (ctx.position.qty > 0 and close >= ctx.position.avg_entry_price + 1.5 * risk) or \
                       (ctx.position.qty < 0 and close <= ctx.position.avg_entry_price - 1.5 * risk):
                        self._breakeven.add((sym, today))
                        # Partial scale + breakeven runner (2026-12-11)
                        # instead of the old full EXIT when price later
                        # returned to entry: bank half at +1.5R now; the
                        # engine's SCALE_OUT_HALF handling then locks the
                        # runner stop at breakeven (_apply_runner_protection
                        # / _arm_runner), so a return to entry scratches the
                        # runner instead of dumping the whole position.
                        # If the target scale-out already fired, the runner
                        # is already breakeven-protected -- do nothing.
                        if self._scale_emit_bar.get(sym) != df.index[-1]:
                            self._scale_emit_bar[sym] = df.index[-1]
                            self._scaled_out.add((sym, today))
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
            has_runner = already_reduced or (profit_dist >= 0.80 * effective_atr)

            # Once expanded into a runner or scaled out, do not kill on routine EMA crosses or VWAP taps --
            # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            if not has_runner:
                trade_age_mins = self._age_mins(ctx, symbol)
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

                # Thesis broken: Momentum faded (1.5 ATR breathing room),
                # only if not runner and past the same 8m incubation as
                # the EMA fade above (was unguarded: minute-1 dump).
                if trade_age_mins >= 8.0 and ctx.position.qty > 0 and close < (vwap_val - 1.5 * effective_atr):
                    return Signal(
                        symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                        strategy=self.name, reason="Momentum faded (Close < VWAP - 1.5 ATR)", price=close
                    )
                elif trade_age_mins >= 8.0 and ctx.position.qty < 0 and close > (vwap_val + 1.5 * effective_atr):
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
        self._clear_own_state(symbol)
        if not self._entry_allowed(ctx, symbol, today):
            return None
        if len(df) < 30:
            return None
        _needed = ("ema9", "ema20", "vwap", "macd_hist", "rsi14", "atr14",
                   "vol_z", "open", "high", "low")
        if any(_fin(c) is None for c in _needed) or any(
                _fin(c, prev) is None for c in ("ema9", "ema20", "macd_hist")):
            return None
        # =============================================================================

        cutoff_t = time.fromisoformat(p["entry_cutoff_time"])
        if now_time > cutoff_t:
            return None
        # =============================================================================
        # [MODIFIED 2026-12-18]: Opt-in 10:00-10:30 ET Opening Reversal Skip Guard
        # ORIGINAL INTENT: BearMomentum allowed short entries during the 10:00-10:30 ET
        # macro/reversal whipsaw window without any window exclusion.
        # REASON FOR CHANGE: 4-cohort audit showed 10:00-10:30 ET bear_momentum shorts lost
        # heavily across Run 3, Run 1, and Dec 18 with zero trades in Run 4.
        # SAFE ROLLBACK: Leave skip_10am_reversal=False (default).
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # (no 10:00-10:30 ET skip guard in bear_momentum)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if (p.get("skip_10am_reversal") is True
                and time(10, 0) <= now_time < time(10, 30)):
            return None
        # =============================================================================
        # Emission dedup: continuation_short re-fires every bar in a
        # downtrend and rejection does not consume the day gate; same
        # symbol within 5m is the same setup (pipeline/Gemini load).
        _last_emit = self._last_emit.get(sym)
        if _last_emit is not None:
            try:
                if (df.index[-1] - _last_emit).total_seconds() < 5 * 60:
                    return None
            except TypeError:
                pass

        # Afternoon derisk ramp: full size until afternoon_derisk_start
        # (14:30), then linearly down to derisk_floor at
        # afternoon_derisk_floor_time (15:30), floored thereafter.
        # Late breakdown shorts face MOC imbalance / squeeze risk, but
        # they still participate -- smaller, not banned.
        _floor = float(p.get("derisk_floor", 0.30)
                       if p.get("derisk_floor") is not None else 0.30)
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
            er20 = _fin("er20") or 0.0  # NaN er20 used to fail open here
            if vol_z <= 0.5 and er20 <= 0.30:
                return None

        confidence = min(0.85, 0.55 + 0.05 * max(0.0, vol_z) + 0.1 * (_fin("er20") or 0.0))

        # Structural regime check: Prevent VWAP traps
        # If ema20 is above VWAP, the structural trend is UP. Don't take momentum shorts.
        # If ema20 is below VWAP, the structural trend is DOWN. Don't take momentum longs.
        # EXCEPTION: In the first 30 minutes, EMAs are still catching up to the overnight gap
        # relative to the VWAP reset, so we ignore structural checks before 10:00 AM ET.
        ema20_now = _fin("ema20") or 0.0
        vwap_now = _fin("vwap") or 0.0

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
            _et_idx = df.index.tz_convert(_ET)
            rth_bars = df[(_et_idx.date == et_date) & (_et_idx.time >= _time(9, 30))]
            _day_bars = df[_et_idx.date == et_date]
            session_open = (float(rth_bars.iloc[0]["open"]) if not rth_bars.empty
                            else float(_day_bars.iloc[0]["open"]) if not _day_bars.empty
                            else close)
            structural_uptrend = session_open > ema20_now
            # =============================================================================

        is_long_structurally_sound, long_block_reason = _entry_location_assessment(
            symbol, close, vwap_now, effective_atr, OrderSide.BUY, max_stretch_atr=2.5
        )
        is_short_structurally_sound, short_block_reason = _entry_location_assessment(
            symbol, close, vwap_now, effective_atr, OrderSide.SELL, max_stretch_atr=2.5
        )

        # BNF Panic Blocker: Don't short if the stock is deeply oversold on the multi-day chart
        daily_sma = float(ctx.daily_sma20) if (
            ctx.daily_sma20 and math.isfinite(float(ctx.daily_sma20))) else 0.0

        is_bnf_panic = False
        if daily_sma > 0:
            stretch_pct = ((daily_sma - close) / daily_sma) * 100.0
            if stretch_pct > 15.0:
                is_bnf_panic = True

        # Trend continuation: in an intact downtrend, price tests EMA9 and confirms resistance
        ema9_val = _fin("ema9") or close
        ema20_val = _fin("ema20") or close
        high_px = _fin("high") or close
        open_px = _fin("open") or close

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
            # Structural uptrend / VWAP stretch / BNF panic derisk below
            # (like momentum) instead of vetoing: bear participates small
            # rather than going dark in exactly the tapes it hedges.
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
            # =============================================================================
            # [MODIFIED 2026-12-18]: Opt-in Counter-SPY VWAP & Above-RTH-Open Short Guards
            # ORIGINAL INTENT: SPY-bull only derisked 0.50x when SPY was TREND_UP; stocks up
            # strongly above RTH open (CRWV +5.3%, ANET +1.9% on 2026-12-18) still shorted on
            # intraday VWAP pullbacks while SPY held above VWAP in SIDEWAYS_CHOP.
            # REASON FOR CHANGE: When enabled via preset params, block shorts fighting SPY > VWAP
            # or green stocks above RTH open unless confirmed idiosyncratic weakness (rs <= 0.35).
            # SAFE ROLLBACK: Leave block_counter_spy_vwap=False / block_short_above_open_pct=None.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # spy_factor = 0.50 if (spy_bullish and not is_idiosyncratic_weakness) else 1.0
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if (p.get("block_counter_spy_vwap") is True
                    and getattr(ctx, "spy_vwap_bias", None) == "above"
                    and not is_idiosyncratic_weakness):
                return None
            _max_above_open_pct = p.get("block_short_above_open_pct")
            if _max_above_open_pct is not None and not is_idiosyncratic_weakness:
                try:
                    _pct_lim = float(_max_above_open_pct)
                except (TypeError, ValueError):
                    _pct_lim = None
                if _pct_lim is not None and math.isfinite(_pct_lim):
                    _idx_et = df.index.tz_convert(ET) if getattr(df.index, "tz", None) is not None else df.index.tz_localize("UTC").tz_convert(ET)
                    _today_d = _idx_et[-1].date()
                    _rth = df[(_idx_et.date == _today_d) & (_idx_et.time >= time(9, 30))]
                    if not _rth.empty:
                        _rth_open = float(_rth.iloc[0]["open"])
                        if math.isfinite(_rth_open) and _rth_open > 0 and close > _rth_open * (1.0 + _pct_lim / 100.0):
                            return None
            # SPY-bull is a derisk, not a veto (2026-12-11, no-halt
            # policy): counter-trend shorts participate at half size;
            # confirmed idiosyncratic weakness (rs <= 0.35) keeps full size.
            spy_factor = 0.50 if (spy_bullish and not is_idiosyncratic_weakness) else 1.0
            # =============================================================================
            # =============================================================================

            # Floored risk: risk manager widens stops to >=0.45% of price;
            # target/breakeven R must use executable risk, not raw ATR.
            risk = max(p["atr_stop_mult"] * effective_atr, 0.0045 * close)
            stop = close + risk
            target_px = close - float(p.get("reward_risk", 1.8)) * risk
            self._set_target(symbol, target_px, risk=risk)

            _struct_factor = 0.60 if structural_uptrend else 1.0
            if is_short_structurally_sound:
                _loc_factor = 1.0
            else:
                _stretch = (vwap_now - close) / effective_atr if effective_atr > 0 else 0.0
                _loc_factor = (max(0.35, min(0.6, 2.5 / _stretch))
                               if _stretch > 0 else 0.6)
            _bnf_factor = 0.40 if is_bnf_panic else 1.0
            size_mult = (afternoon_factor * spy_factor * capitulation_factor
                         * stretch_factor * _struct_factor * _loc_factor
                         * _bnf_factor)
            if not math.isfinite(size_mult):
                size_mult = _floor
            size_mult = max(_floor, min(1.0, size_mult))

            self._last_emit[sym] = df.index[-1]
            trigger_reason = "EMA9<EMA20 cross" if crossed_down else "EMA9 rejection continuation"
            reason = f"{trigger_reason} below VWAP, MACD falling, RSI {rsi:.0f}"
            if size_mult < 0.999:
                reason += f" [derisk x{size_mult:.2f}]"
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=round(confidence * (0.75 + 0.25 * size_mult), 4),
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
