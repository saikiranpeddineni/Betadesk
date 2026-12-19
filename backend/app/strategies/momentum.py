"""EMA momentum crossover with trend and volume filters.

Long on a fresh EMA9/EMA20 cross in the direction of VWAP with expanding
MACD histogram; exit early when the cross reverses (in addition to the
protective bracket). Shorts mirror the setup below VWAP.
"""

from __future__ import annotations

import math
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment


@register
class MomentumCross(Strategy):
    name = "momentum"
    description = "EMA9/EMA20 crossover aligned with VWAP and MACD momentum"
    default_params = {
        "rsi_min": 50.0,
        "rsi_max": 85.0,
        "vol_z_min": 0.0,
        "atr_stop_mult": 2.0,
        "reward_risk": 2.5,
        "incubation_minutes": 15.0,      # post-entry shield before fade exits
        # Entry delay is its OWN explicit default (2026-12-11 research fix):
        # it no longer inherits incubation_minutes, so tuning the post-entry
        # shield cannot silently move the first-entry time (or vice versa).
        "entry_delay_minutes": 15.0,     # minutes after open before entries
        "entry_cutoff_time": "15:58",
        "short_rsi_floor": 30.0,         # no climax shorts below this RSI
        "derisk_floor": 0.30,            # dynamic_size_multiplier floor (never a veto)
        # =============================================================================
        # [MODIFIED 2026-12-18]: Opt-in counter-SPY VWAP (long & short) & above-RTH-open guards
        # ORIGINAL INTENT: MomentumCross had only soft spy_adverse_long/short 0.50x derisking.
        # REASON FOR CHANGE: Add block_counter_spy_vwap_long=False alongside existing short flags.
        # SAFE ROLLBACK: Leave defaults False/None; prior lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "block_counter_spy_vwap": False,
        # "block_short_above_open_pct": None,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "block_counter_spy_vwap": False,
        "block_counter_spy_vwap_long": False,
        "block_short_above_open_pct": None,
        # =============================================================================
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # Base clamps only reward_risk/time params. A stale DB payload with
        # e.g. atr_stop_mult<=0 would emit a wrong-side stop, rsi_min>
        # rsi_max starves longs, derisk_floor>1 inflates size. Bound every
        # numeric param to its sane neighbourhood (tunable-params range).
        _bounds = {"rsi_min": (0.0, 90.0), "rsi_max": (10.0, 100.0),
                   "vol_z_min": (-3.0, 5.0), "atr_stop_mult": (0.5, 4.0),
                   "reward_risk": (1.2, 5.0), "incubation_minutes": (0.0, 60.0),
                   "entry_delay_minutes": (0.0, 120.0),
                   "short_rsi_floor": (0.0, 60.0), "derisk_floor": (0.05, 1.0)}
        for _k, (_lo, _hi) in _bounds.items():
            _v = self.params.get(_k)
            if _v is not None:
                self.params[_k] = max(_lo, min(_hi, float(_v)))
        if self.params["rsi_max"] <= self.params["rsi_min"]:
            self.params["rsi_min"] = self.default_params["rsi_min"]
            self.params["rsi_max"] = self.default_params["rsi_max"]
        self._traded: set[tuple[str, object]] = set()
        self._targets: dict[str, float] = {}
        self._scaled_out: set[tuple[str, object]] = set()
        self._vwap_fade_count: dict[str, int] = {}
        self._max_qty_seen: dict[str, float] = {}
        self._pos_first_seen: dict[str, datetime] = {}
        self._scale_emit_bar: dict[str, object] = {}

    def reset(self) -> None:
        self._traded.clear()
        self._targets.clear()
        self._scaled_out.clear()
        self._vwap_fade_count.clear()
        self._fade_bars.clear()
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
        """True if the position was already reduced (partial banked by the
        engine/broker tranche, bank-1R, decay harvest...). Engine sets
        initial_qty from the lot's CURRENT qty, so qty<initial_qty alone
        misses reductions; the max qty we have observed does not."""
        sym = symbol.upper()
        seen = self._max_qty_seen.get(sym, 0.0)
        ref = max(seen, abs(initial) if initial else 0.0)
        reduced = ref > 0 and abs(qty) < ref * 0.99
        self._max_qty_seen[sym] = max(seen, abs(qty))
        return reduced

    def _age_mins(self, ctx: StrategyContext, symbol: str) -> float:
        """Trade age robust to bogus opened_at: Alpaca positions rebuilt
        without meta get opened_at=now on EVERY call (age pinned ~0,
        incubation never expires); a future opened_at must not bypass
        incubation either. First time WE saw the position is a floor."""
        sym = symbol.upper()
        now = ctx.now
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo("America/New_York"))
        first = self._pos_first_seen.setdefault(sym, now)
        start = first
        opened = getattr(ctx.position, "opened_at", None)
        if isinstance(opened, datetime):
            # opened_at >1 day in the future is a default/replay-clock
            # artifact, not clock skew: age unknown, do not pin at 0.
            _op = opened if opened.tzinfo else opened.replace(
                tzinfo=ZoneInfo("America/New_York"))
            if (_op - now).total_seconds() > 86400:
                return 999.0
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=ZoneInfo("America/New_York"))
            start = min(start, opened)
        return max(0.0, (now - start).total_seconds() / 60.0)

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.60,
        Regime.VOLATILE: 0.80,
    }

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        ET = ZoneInfo("America/New_York")
        sym = symbol.upper()
        _pos = ctx.position
        _own = _pos is not None and _pos.qty != 0 and _pos.strategy == self.name
        if not _own:
            # Flat / foreign / zero-qty: stale per-trade state must clear
            # even on a short or NaN frame (previously the len/NaN guards
            # returned first and stale scale/fade state survived).
            self._clear_own_state(symbol)
            if _pos is not None and _pos.qty != 0:
                return None
        if df is None or len(df) == 0 or not isinstance(df.index, pd.DatetimeIndex):
            return None
        if df.index.tz is None:
            # Naive index = ET wall clock (strategy convention); without
            # this tz_convert raises and the engine swallows the strategy.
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
        cutoff_t = time.fromisoformat(p["entry_cutoff_time"])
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

        # Position Management (Runner Scaling & Incubation Protection).
        # Runs even on short/NaN-indicator frames: EOD/scale exits must
        # not die because ema/macd warmup is missing.
        if _own:
            self._note_own_position(symbol)
            already_reduced = self._note_qty(
                symbol, ctx.position.qty, ctx.position.initial_qty)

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

            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            stop_px = ctx.position.stop_loss
            today = df.index[-1].tz_convert(ET).date()

            # Target Scale-Out (50% at 2.5R to lock in gains and fund runner).
            # The engine suppresses scale-outs (peak<1R, Gemini veto, qty<2,
            # resize failure) expecting a later retry, and separately banks
            # its own predicted-peak/bank-1R tranche at the same target.
            # Pre-marking _scaled_out made suppression permanent; ignoring
            # an engine tranche double-banked. Retry on a later bar while
            # qty is unreduced; never emit once qty actually dropped.
            target = self._targets.get(sym) or self._targets.get(symbol)
            if target and not already_reduced:
                if (ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target):
                    if self._scale_emit_bar.get(sym) == df.index[-1]:
                        return None
                    self._scale_emit_bar[sym] = df.index[-1]
                    self._scaled_out.add((sym, today))
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.SCALE_OUT_HALF,
                        confidence=1.0,
                        strategy=self.name,
                        reason=f"Scaled out 50% at target ({p.get('reward_risk', 2.5):.1f}R)",
                        price=close,
                    )

            is_ratcheted = False
            if stop_px is not None:
                if ctx.position.qty > 0 and stop_px > entry_px:
                    is_ratcheted = True
                elif ctx.position.qty < 0 and stop_px < entry_px:
                    is_ratcheted = True
            has_runner = already_reduced or is_ratcheted
            vwap_val = _fin("vwap")
            if vwap_val is None or vwap_val <= 0:
                return None

            # Active runner: let it run with the engine's dynamic profit ratchet!
            # The runner ignores routine 1-min EMA crosses; only exits if structural thesis breaks across VWAP - 0.5 ATR
            if has_runner:
                if ctx.position.qty > 0 and close < (vwap_val - 0.5 * effective_atr):
                    return Signal(
                        symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                        strategy=self.name, reason="Runner momentum thesis broken (Close < VWAP - 0.5 ATR)", price=close
                    )
                elif ctx.position.qty < 0 and close > (vwap_val + 0.5 * effective_atr):
                    return Signal(
                        symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                        strategy=self.name, reason="Runner momentum thesis broken (Close > VWAP + 0.5 ATR)", price=close
                    )
                return None

            # Non-runner initial position: INCUBATION PROTECTION
            # Do NOT panic exit during the incubation window!
            trade_age_mins = self._age_mins(ctx, symbol)
            _inc = p.get("incubation_minutes", 15.0)
            incubation = 15.0 if _inc is None else float(_inc)

            if trade_age_mins < incubation:
                # Under incubation: let the position breathe, protected solely by the structural stop
                self._vwap_fade_count[sym] = 0
                return None

            # Post-incubation thesis invalidation: require confirmed breakdown beyond VWAP - 0.75 ATR
            fade_dist = 0.75 * effective_atr
            long = ctx.position.qty > 0
            faded = close < vwap_val - fade_dist if long else close > vwap_val + fade_dist
            if self._record_fade(sym, df.index[-1], long, faded) >= 2:
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason=("Momentum thesis broken (confirmed bars below VWAP - 0.75 ATR)"
                            if long else "Momentum thesis broken (confirmed bars above VWAP + 0.75 ATR)"),
                    price=close,
                )

            # Symmetric VWAP-state invalidation (2026-12-11 research fix).
            # The old guard was disposition-asymmetric: an underwater trade
            # holding above VWAP was held, but a WINNING trade in the exact
            # same VWAP state was cut on the EMA cross -- systematically
            # truncating winners while riding losers (momentum-fade exits
            # were ~-$17k in the DB). The exit now depends only on VWAP
            # state, never on entry price / P&L sign: an EMA cross against
            # the position exits only if price has also lost VWAP by
            # 0.25 ATR (long) / reclaimed it by 0.25 ATR (short); otherwise
            # winner and loser alike are held through the consolidation.
            if ctx.position.qty > 0 and crossed_down:
                if close >= (vwap_val - 0.25 * effective_atr):
                    return None  # VWAP support intact, whatever the P&L sign
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=0.9,
                    strategy=self.name,
                    reason="EMA9 crossed back below EMA20 and lost VWAP -- momentum faded",
                    price=close,
                )
            if ctx.position.qty < 0 and crossed_up:
                if close <= (vwap_val + 0.25 * effective_atr):
                    return None  # VWAP resistance intact, whatever the P&L sign
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=0.9,
                    strategy=self.name,
                    reason="EMA9 crossed back above EMA20 and reclaimed VWAP -- momentum faded",
                    price=close,
                )

            return None

        # =============================================================================
        # [MODIFIED 2026-10-14]: Wire Canonical Re-entry Gate to Momentum (P1-17)
        # ORIGINAL INTENT: Lacked canonical _entry_allowed gate on candidate entries.
        # REASON FOR CHANGE: Enforce P1-17: unify re-entry and day-gate under _entry_allowed.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # (Removed once-per-day block that was added later)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._clear_own_state(symbol)
        today = df.index[-1].tz_convert(ET).date()
        if not self._entry_allowed(ctx, symbol, today):
            return None
        # Entry needs the full enriched frame, finite (inf passed the old
        # isna check and produced inf stops/targets).
        if len(df) < 30:
            return None
        _needed = ("ema9", "ema20", "vwap", "macd_hist", "rsi14", "atr14",
                   "vol_z", "open", "high", "low")
        if any(_fin(c) is None for c in _needed) or any(
                _fin(c, prev) is None for c in ("ema9", "ema20", "macd_hist")):
            return None
        # =============================================================================

        if atr <= 0 or vol_z < p["vol_z_min"]:
            return None

        if now_time > cutoff_t:
            return None
        confidence = min(0.85, 0.55 + 0.05 * max(0.0, vol_z) + 0.1 * (_fin("er20") or 0.0))

        # Structural regime check: Prevent VWAP traps
        # If ema20 is above VWAP, the structural trend is UP. Don't take momentum shorts.
        # If ema20 is below VWAP, the structural trend is DOWN. Don't take momentum longs.
        # EXCEPTION: In the first 30 minutes, EMAs are still catching up to the overnight gap
        # relative to the VWAP reset, so we ignore structural checks before 10:00 AM ET.
        ema20_now = _fin("ema20") or 0.0
        vwap_now = _fin("vwap") or 0.0
        if vwap_now <= 0:
            return None

        minutes_from_open = (now_time.hour - 9) * 60 + now_time.minute - 30

        # =============================================================================
        # [MODIFIED 2026-10-29]: Enforce 15-Minute Opening Incubation Window
        # ORIGINAL INTENT: incubation_minutes: 15.0 was defined in default_params, but was not
        # actively enforced in on_bar.
        # REASON FOR CHANGE: During the first 15 minutes of regular market trading (09:30-09:45 ET),
        # 1-minute EMA9/EMA20 crosses are volatile noise unanchored from session VWAP, firing false
        # counter-trend shorts into strong opening drives (e.g. NBIS short at 09:31 ET on August 3rd).
        # Enforcing incubation_minutes allows initial price discovery to complete before taking EMA crosses.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # No incubation check was enforced here
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Entry delay is separate from the post-entry incubation shield and
        # has its own explicit default (15m); explicit 0 means "enter from
        # the open". It never inherits incubation_minutes.
        _delay = p.get("entry_delay_minutes", 15.0)
        incubation_min = 15.0 if _delay is None else float(_delay)
        if minutes_from_open < incubation_min:
            return None
        # =============================================================================

        if minutes_from_open > 30:
            structural_uptrend = ema20_now > vwap_now
            structural_downtrend = ema20_now < vwap_now
        else:
            # In the first 30 min, EMA20 vs session-VWAP is unreliable (VWAP resets at open).
            # Use gap direction — today's open vs yesterday's EMA20 — as structural bias.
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
            # Stale frame with no bars today: old code IndexError'd here
            # and the engine swallowed the whole strategy evaluation.
            session_open = (float(rth_bars.iloc[0]["open"]) if not rth_bars.empty
                            else float(_day_bars.iloc[0]["open"]) if not _day_bars.empty
                            else close)
            structural_uptrend = session_open > ema20_now
            structural_downtrend = session_open < ema20_now
            # =============================================================================

        _mover_pct = ctx.mover_change_pct if (
            isinstance(ctx.mover_change_pct, (int, float))
            and math.isfinite(ctx.mover_change_pct)) else 0.0
        max_long_stretch = 4.5 if (ctx.mover_bias == "gainer" or _mover_pct >= 5.0) else 2.5
        is_long_structurally_sound, long_block_reason = _entry_location_assessment(
            symbol, close, vwap_now, effective_atr, OrderSide.BUY, max_stretch_atr=max_long_stretch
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

        open_px = _fin("open") or close

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore High-Conviction Clean EMA9/EMA20 Crosses
        # ORIGINAL INTENT: Added continuation_long/short to enter whenever price touched EMA9
        # in an intact trend to capture intraday continuation moves.
        # REASON FOR CHANGE: Continuation logic triggered 721 chop entries (-$1,406 PnL),
        # whereas the proven 51cb247 baseline uses pure, decisive EMA crosses (38 trades, +$680 PnL).
        # SAFE ROLLBACK: The continuation code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Trend continuation: in an intact trend, price tests EMA9 and confirms support
        # continuation_long = (
        #     ema9_val > ema20_val
        #     and low_px <= ema9_val * 1.002
        #     and close > open_px
        #     and close >= ema9_val
        #     and float(last["macd_hist"]) > 0
        # )
        # continuation_short = (
        #     ema9_val < ema20_val
        #     and high_px >= ema9_val * 0.998
        #     and close < open_px
        #     and close <= ema9_val
        #     and float(last["macd_hist"]) < 0
        # )
        #
        # long_trigger = (crossed_up or continuation_long) and (close >= open_px)
        # short_trigger = (crossed_down or continuation_short) and (close <= open_px)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        long_trigger = crossed_up and (close >= open_px)
        short_trigger = crossed_down and (close <= open_px)
        # =============================================================================

        # Macro alignment as DERISK, not veto (2026-12-11, no-halt policy):
        # counter-SPY momentum still participates at reduced size.
        spy_adverse_long = (getattr(ctx, "spy_vwap_bias", None) == "below"
                            and getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN)
        spy_adverse_short = (getattr(ctx, "spy_vwap_bias", None) == "above"
                             and getattr(ctx, "spy_regime", None) == Regime.TREND_UP)

        _floor = float(p.get("derisk_floor", 0.30)
                       if p.get("derisk_floor") is not None else 0.30)

        def _size_mult(*factors: float) -> float:
            mult = 1.0
            for f in factors:
                if f is not None and math.isfinite(f):
                    mult *= f
            return max(_floor, min(1.0, mult))

        def _stretch_factor(sound: bool, max_stretch: float) -> float:
            if sound:
                return 1.0
            stretch = abs(close - vwap_now) / effective_atr if effective_atr > 0 else 0.0
            if stretch <= 0:
                return 0.6
            return max(0.35, min(0.6, max_stretch / stretch))

        eff_rsi_max = max(88.0, p["rsi_max"]) if ctx.mover_bias == "gainer" else p["rsi_max"]
        # =============================================================================
        # [MODIFIED 2026-10-13]: Require Decisive Rising/Falling MACD Histogram
        # ORIGINAL INTENT: (float(last["macd_hist"]) > float(prev["macd_hist"]) or continuation_long)
        # allowed continuation trades to bypass rising MACD requirement.
        # REASON FOR CHANGE: With continuation entries deprecated, require confirmed rising MACD
        # for longs and confirmed falling MACD for shorts (51cb247 logic).
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # and (float(last["macd_hist"]) > float(prev["macd_hist"]) or continuation_long)
        # ...
        # and (float(last["macd_hist"]) < float(prev["macd_hist"]) or continuation_short)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if (
            long_trigger
            and close > vwap_now
            and float(last["macd_hist"]) > float(prev["macd_hist"])
            and p["rsi_min"] <= rsi <= eff_rsi_max
        ):
            # =============================================================================
            # [MODIFIED 2026-12-18]: Opt-in Counter-SPY VWAP Long Guard
            # ORIGINAL INTENT: spy_adverse_long only derisked 0.50x when SPY was TREND_DOWN.
            # REASON FOR CHANGE: 4-cohort audit showed momentum longs with SPY < VWAP lost
            # across Run 4, Run 3, and Run 1 with zero drag on Dec 18; idiosyncratic leaders
            # (rs_score >= 0.65) bypass the guard.
            # SAFE ROLLBACK: Leave block_counter_spy_vwap_long=False (default).
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # # (no hard counter-SPY VWAP guard on long entries; only 0.50x spy_adverse_long derisk)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _rs_l = getattr(ctx, "rs_score", None)
            _idio_strong_l = (_rs_l is not None and _rs_l >= 0.65)
            if (p.get("block_counter_spy_vwap_long") is True
                    and getattr(ctx, "spy_vwap_bias", None) == "below"
                    and not _idio_strong_l):
                return None
            # =============================================================================
            # Structural-downtrend / VWAP-stretch / adverse-SPY are derisks
            # with a floor, not vetoes: the setup still participates.
            size_mult = _size_mult(
                0.50 if spy_adverse_long else 1.0,
                0.60 if structural_downtrend else 1.0,
                _stretch_factor(is_long_structurally_sound, max_long_stretch),
            )
            # Target geometry uses the SAME effective risk as the stop
            # (atr_stop_mult * effective_atr). The old target used plain
            # ATR while the stop used max(ATR, bar range), so on wide bars
            # the "2.5R" scale-out was really far fewer R than labelled.
            # Risk floor: risk manager widens stops to >=0.45% of price;
            # a tighter raw stop made the labelled 2.5R target <1R of
            # executable risk (engine then suppressed the scale-out).
            risk = max(p["atr_stop_mult"] * effective_atr, 0.0045 * close)
            stop = close - risk
            reason = f"EMA9>EMA20 cross above VWAP, MACD rising, RSI {rsi:.0f}"
            if size_mult < 0.999:
                reason += f" [derisk x{size_mult:.2f}]"
            target_px = round(close + p["reward_risk"] * risk, 4)
            self._set_target(symbol, target_px, risk=close - stop)
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=round(confidence * (0.75 + 0.25 * size_mult), 4),
                strategy=self.name,
                reason=reason,
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=target_px,
                trail_stop_dist=round(effective_atr, 4),
                dynamic_size_multiplier=size_mult,
            )
        # Short RSI floor raised (2026-12-11): the old mirrored floor
        # (100 - rsi_max = 15) allowed climax shorts at RSI 20 into
        # exhaustion. No shorts below short_rsi_floor (30); between the
        # floor and 35 size ramps up from half (derisk, not a ban above it).
        _short_rsi_floor = float(p.get("short_rsi_floor", 30.0)
                                 if p.get("short_rsi_floor") is not None else 30.0)
        if (
            short_trigger
            and close < vwap_now
            and float(last["macd_hist"]) < float(prev["macd_hist"])
            and _short_rsi_floor <= rsi <= (100.0 - p["rsi_min"])
        ):
            # =============================================================================
            # [MODIFIED 2026-12-18]: Opt-in Counter-SPY VWAP & Above-RTH-Open Short Guards
            # ORIGINAL INTENT: momentum.py short_trigger checked only 1m bar open (close <= last["open"]),
            # and spy_adverse_short only derisked 0.50x (AMD -$192.78, SKHY -$163.03, MU -$155.07, GLD -$18.28
            # all lost shorting while SPY > VWAP on 2026-12-18).
            # REASON FOR CHANGE: When enabled in preset params, skip momentum shorts against SPY > VWAP
            # or green stocks above RTH open unless confirmed idiosyncratic weakness (rs <= 0.35).
            # SAFE ROLLBACK: Leave block_counter_spy_vwap=False / block_short_above_open_pct=None.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _rs_s = getattr(ctx, "rs_score", None)
            _idio_weak_s = (_rs_s is not None and _rs_s <= 0.35)
            if (p.get("block_counter_spy_vwap") is True
                    and getattr(ctx, "spy_vwap_bias", None) == "above"
                    and not _idio_weak_s):
                return None
            _max_above_open_s = p.get("block_short_above_open_pct")
            if _max_above_open_s is not None and not _idio_weak_s:
                try:
                    _pct_lim_s = float(_max_above_open_s)
                except (TypeError, ValueError):
                    _pct_lim_s = None
                if _pct_lim_s is not None and math.isfinite(_pct_lim_s):
                    _idx_et_s = df.index.tz_convert(ZoneInfo("America/New_York")) if getattr(df.index, "tz", None) is not None else df.index.tz_localize("UTC").tz_convert(ZoneInfo("America/New_York"))
                    _today_d_s = _idx_et_s[-1].date()
                    _rth_s = df[(_idx_et_s.date == _today_d_s) & (_idx_et_s.time >= time(9, 30))]
                    if not _rth_s.empty:
                        _rth_open_s = float(_rth_s.iloc[0]["open"])
                        if math.isfinite(_rth_open_s) and _rth_open_s > 0 and close > _rth_open_s * (1.0 + _pct_lim_s / 100.0):
                            return None
            # =============================================================================
        # =============================================================================
            _rsi_factor = (1.0 if rsi >= 35.0 else
                           0.5 + 0.5 * max(0.0, (rsi - _short_rsi_floor)
                                           / max(1e-9, 35.0 - _short_rsi_floor)))
            size_mult = _size_mult(
                0.50 if spy_adverse_short else 1.0,
                0.60 if structural_uptrend else 1.0,
                _stretch_factor(is_short_structurally_sound, 2.5),
                0.40 if is_bnf_panic else 1.0,
                _rsi_factor,
            )
            risk = max(p["atr_stop_mult"] * effective_atr,
                       0.0045 * close)  # same floored risk as stop
            stop = close + risk
            reason = (
                f"EMA9<EMA20 cross below VWAP, MACD falling, RSI {rsi:.0f}"
                if crossed_down
                else f"EMA9 trend continuation pullback below VWAP, RSI {rsi:.0f}"
            )
            if size_mult < 0.999:
                reason += f" [derisk x{size_mult:.2f}]"
            target_px = round(close - p["reward_risk"] * risk, 4)
            self._set_target(symbol, target_px, risk=stop - close)
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=round(confidence * (0.75 + 0.25 * size_mult), 4),
                strategy=self.name,
                reason=reason,
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=target_px,
                trail_stop_dist=round(effective_atr, 4),
                dynamic_size_multiplier=size_mult,
            )
        return None

