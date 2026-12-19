"""RSI(2) dip-buy reversion (Connors-style, adapted intraday).

Buy brief panic dips inside an intact intraday uptrend: RSI(2) at an
extreme low while price holds above VWAP with a rising EMA50. Exits on
RSI(2) normalization or the protective bracket. A mirrored short probe
(RSI(2) >= 95 below VWAP/EMA50, EMA50 falling) participates at a 0.40x
base derisk -- upward drift makes the short side structurally weaker,
so it trades small rather than not at all.

DB forensic: rsi2 -$3,595 with a 1.75-2.0R profit gate, RSI exit 80,
2.0 ATR / 0.60% stops and a 2.5R target -- winners were held for a
normalization that rarely paid that much, so they round-tripped.
Defaults now bank half at RSI 70 once +0.5R is reached, with tighter
stops (1.25 ATR / 0.35%) and a 1.5R target.
"""

from __future__ import annotations

import math

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment


@register
class Rsi2Reversion(Strategy):
    name = "rsi2_reversion"
    description = "Buy RSI(2) panic dips inside an intact intraday uptrend"
    # =============================================================================
    # [MODIFIED 2026-11-18]: Disable Rsi2Reversion by Default (Bleed Elimination)
    # ORIGINAL INTENT: Enabled by default, generated 290 trades and -$3,594.56 loss in Betadesk.
    # REASON FOR CHANGE: Forensic audit proved rsi2_reversion churns high trade frequency with negative
    # expectancy. In Betadesk-Peak it was dormant (only 1 trade). Setting enabled_by_default = False
    # eliminates -$3,594 in bleed and commission drag while preserving strategy code for manual activation.
    # SAFE ROLLBACK: Set enabled_by_default = True.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enabled_by_default: bool = True  # all-10 participation: preset + defaults enable; expectancy floor sizes it
    # =============================================================================
    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.00,
        Regime.TREND_DOWN: 0.30,  # floored derisk, not impossible composite
        Regime.RANGE: 1.30,       # Primary sweet spot for mean reversion
        Regime.VOLATILE: 0.40,
    }

    default_params = {
        "rsi2_entry": 5.0,        # Extreme panic dip only (5.0 vs 10.0)
        "rsi2_exit": 70.0,        # was 80: RSI(2) rarely sustains 80 intraday; bank earlier
        "rsi2_profit_r": 0.5,     # was 1.75R: normalization exit unlocks at +0.5R, not after round-trip
        "scale_out_half": True,   # bank half at normalization, runner rides (scale-outs were the profitable exit type)
        "ema_slope_lookback": 15,
        "atr_stop_mult": 1.25,    # was 2.0: tighter stop, dip thesis is wrong quickly or not at all
        "min_stop_pct": 0.0035,   # 0.35% minimum stop cushion (was 0.60%)
        "reward_risk": 1.5,       # was 2.5: target the move RSI(2) normalization actually delivers
        "start_time": "10:00",  # 09:30 bucket toxic; dip-buy after open settles
        "end_time": "14:30",
        "skip_volatile_regime": True,  # volatile derisks in pipeline, never a hard skip
        "require_stabilization": True, # Enforce stabilization: reject lower-low knives
        "enable_short": True,   # mirrored short probe (below), derisked -- not a ban
        "rsi2_short_entry": 95.0,      # short probe trigger: RSI(2) spike extreme
        "short_size_multiplier": 0.40, # short probe base derisk vs long dip-buys
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled=enabled)
        self._scaled_out: set[str] = set()
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._scaled_out.clear()
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        if df.empty:
            return None
        last = df.iloc[-1]
        close = float(last["close"])
        # Position management must not depend on entry warmup: the old
        # len<70 / NaN-indicator early return also suppressed the EOD
        # exit and normalization harvest for an open position whenever
        # the frame shrank or an indicator went NaN. Entry still
        # requires the full warmup (checked after position management).
        _rsi2_raw = last.get("rsi2")
        rsi2 = float(_rsi2_raw) if pd.notna(_rsi2_raw) else float("nan")
        _atr_raw = last.get("atr14")
        atr = float(_atr_raw) if pd.notna(_atr_raw) else float("nan")

        # Release scale-out memory once position is flat (upper-cased:
        # base _clear_flat_state discards the upper-case key, so a
        # lower-case symbol entry would otherwise go stale).
        if ctx.position is None or ctx.position.strategy != self.name:
            self._scaled_out.discard(symbol.upper())
            self._clear_flat_state(symbol)
        else:
            self._note_own_position(symbol)
        if ctx.position is not None and ctx.position.strategy != self.name:
            return None  # another strategy holds it: no entry generation

        # --- Position Management (Symmetric Profit Harvest) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            from datetime import time
            from zoneinfo import ZoneInfo
            ET = ZoneInfo("America/New_York")
            now_time = df.index[-1].astimezone(ET).time()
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

            if not (math.isfinite(close) and math.isfinite(rsi2)
                    and math.isfinite(atr) and atr > 0):
                return None  # EOD above still fired; no harvest on bad data
            # Avoid premature exit: Only exit on RSI normalization IF trade has achieved structural profit target (>= 1.75 ATR)
            entry_px = ctx.position.avg_entry_price
            min_profit_r = p.get("rsi2_profit_r", 0.5)
            initial = ctx.position.initial_qty
            is_runner = initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99

            # True Financial Risk Unit (in sync with portfolio tracker's initial_risk_per_share)
            # Profit gate is in R of the ACTUAL initial stop distance.
            # Prefer the recorded initial_risk (live stop_loss ratchets);
            # fall back to the stop distance, then to the entry geometry
            # (min_stop_pct cushion vs ATR stop, whichever bound at entry).
            _init_risk = getattr(ctx.position, "initial_risk", None)
            stop_px = ctx.position.stop_loss
            if _init_risk is not None and float(_init_risk) > 1e-4:
                risk_unit = float(_init_risk)
            elif stop_px is not None and abs(entry_px - stop_px) > 1e-4:
                risk_unit = abs(entry_px - stop_px)
            else:
                risk_unit = max(entry_px * p.get("min_stop_pct", 0.0035), p.get("atr_stop_mult", 1.25) * atr)

            # =============================================================================
            # [MODIFIED 2026-10-13]: Restore 51cb247 Clean RSI(2) Normalization Exit
            # ORIGINAL INTENT: Required min_dist profit hurdles before exiting on RSI2 normalization.
            # REASON FOR CHANGE: Trapped positions in decaying trades, forcing 118 trades and -$920 PnL
            # across the backtest. Restoring native RSI2 exit cleans up losing positions instantly at normalization.
            # SAFE ROLLBACK: Previous runner and profit gate code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     ...
            # if ctx.position.qty > 0:
            #     profit_dist = close - entry_px
            #     # min_profit_r is in R units: scale by actual risk, not raw ATR
            # (stop is ~2 ATR, so atr-scaling exited at ~0.9R, not 1.75R)
            # Profit gate is purely R-based now: the old extra
            # max(..., 0.75% of entry) floor silently overrode a
            # lowered rsi2_profit_r (0.5R of a ~0.5% stop is 0.25%),
            # so the gate never actually got easier.
            min_dist = min_profit_r * risk_unit
            #     if rsi2 >= p["rsi2_exit"] and profit_dist >= min_dist:
            #         ...
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-14]: Restore RSI(2) Profit Normalization Gate & Runner Protection (P1-16 / Finding 5.2)
            # ORIGINAL INTENT: Unconditionally exited on rsi2 >= 80 regardless of profit distance or runner status.
            # REASON FOR CHANGE: Exited winners at +0.5-1.0R on early 1-minute noise. Preserving positions until
            # at least 1.75R (or min_dist) lets runners develop and prevents panic exits. Supports scale_out_half.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if ctx.position.qty > 0 and rsi2 >= p["rsi2_exit"]:
            #     return Signal(
            #         symbol=symbol,
            #         action=SignalAction.EXIT,
            #         confidence=0.9,
            #         strategy=self.name,
            #         reason=f"RSI(2) normalized to {rsi2:.0f}",
            #         price=close,
            #     )
            # elif ctx.position.qty < 0 and rsi2 <= 100 - p["rsi2_exit"]:
            #     return Signal(
            #         symbol=symbol,
            #         action=SignalAction.EXIT,
            #         confidence=0.9,
            #         strategy=self.name,
            #         reason=f"RSI(2) normalized to {rsi2:.0f}",
            #         price=close,
            #     )
            # return None
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-14]: Runner Parabolic Climax & Multi-Share Scale-Out
            # ORIGINAL INTENT: is_runner blocked all exits unconditionally; scale-out required qty >= 20.
            # REASON FOR CHANGE: Allow runners to harvest profit on true parabolic blow-offs (RSI2 >= 95, gain >= 2.5 ATR)
            # while ignoring routine overbought oscillations, and permit scale_out_half on any lot with qty >= 2.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            # min_dist = max(min_profit_r * atr, entry_px * 0.0075)
            # ...
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            profit_dist = (close - entry_px) if ctx.position.qty > 0 else (entry_px - close)
            if is_runner:
                is_climax = (ctx.position.qty > 0 and rsi2 >= 95.0 and profit_dist >= 2.5 * atr) or (
                    ctx.position.qty < 0 and rsi2 <= 5.0 and profit_dist >= 2.5 * atr
                )
                if is_climax:
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.EXIT,
                        confidence=0.9,
                        strategy=self.name,
                        reason=f"Exhaustion peak harvest on runner: RSI(2) parabolic climax ({rsi2:.0f})",
                        price=close,
                    )
                return None

            # (min_dist computed above from risk_unit; it was previously
            # overwritten here with an ATR-based gate, so rsi2_profit_r
            # never actually measured R vs the stop.)
            normalized = (
                (ctx.position.qty > 0 and rsi2 >= p["rsi2_exit"])
                or (ctx.position.qty < 0 and rsi2 <= 100 - p["rsi2_exit"])
            )
            if normalized:
                if profit_dist < min_dist:
                    return None
                # Scale-out accounting: _scaled_out records an ATTEMPT,
                # not a fill. The engine suppresses SCALE_OUT_HALF below
                # +1.0R peak (this harvest unlocks at +0.5R), and the old
                # code then converted the suppressed bank-half into a
                # full EXIT next bar -- winners capped at ~0.5R while
                # losers ran to -1R. While profit is still below the
                # engine's +1R scale gate, re-emit the scale-out; once
                # profit reaches +1R the bank could execute, so a repeat
                # normalization exits the runner instead of micro-slicing.
                _attempted = symbol.upper() in self._scaled_out
                if (p.get("scale_out_half", True)
                        and abs(ctx.position.qty) >= 2
                        and not (_attempted and profit_dist >= risk_unit)):
                    self._scaled_out.add(symbol.upper())
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.SCALE_OUT_HALF,
                        confidence=0.85,
                        strategy=self.name,
                        reason=f"RSI(2) profit normalization to {rsi2:.0f} (scale out half / bank 50%)",
                        price=close,
                    )
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=0.9,
                    strategy=self.name,
                    reason=f"RSI(2) profit normalization to {rsi2:.0f}",
                    price=close,
                )
            return None
            # =============================================================================

        # Entry warmup (position management above already ran).
        if len(df) < 70 or any(pd.isna(last.get(c)) for c in ("rsi2", "ema50", "atr14")):
            return None
        if not (math.isfinite(close) and close > 0 and math.isfinite(rsi2)
                and math.isfinite(atr) and atr > 0):
            return None
        ema20_now = float(last["ema20"]) if pd.notna(last.get("ema20")) else 0.0
        vwap_now = float(last["vwap"]) if pd.notna(last.get("vwap")) else 0.0
        if not math.isfinite(ema20_now):
            ema20_now = 0.0
        if not math.isfinite(vwap_now):
            vwap_now = 0.0

        from zoneinfo import ZoneInfo
        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        et_date = df.index[-1].tz_convert(ZoneInfo("America/New_York")).date()

        # Structural trend: EMA20 vs VWAP at every time of day. The old
        # <=30-min branch compared session_open to EMA20 INVERTED
        # (open above EMA20 -- price had fallen from the open -- was
        # labelled "uptrend"), and because start_time is 10:00 the very
        # first eligible bar (exactly 30 min after the open) used that
        # inverted branch while 10:01 flipped to EMA20-vs-VWAP. One
        # consistent definition removes both the inversion and the
        # 10:00/10:01 discontinuity.
        structural_uptrend = ema20_now > vwap_now
        structural_downtrend = ema20_now < vwap_now

        if not self._entry_allowed(ctx, symbol, et_date):
            return None

        bar_tr = float(last["high"]) - float(last["low"])
        # Cap the bar-range contribution: one climax bar (bar_tr >> ATR)
        # used to inflate effective_atr without bound, so the stop was
        # sized off the panic bar itself (2.0 x a 5-ATR bar = 10 ATR
        # stop). The bar may widen the ATR by at most 50%.
        effective_atr = max(atr, min(bar_tr, 1.5 * atr)) if atr > 0 else atr
        is_green = close > float(last["open"])
        is_red = close < float(last["open"])

        if atr <= 0:
            return None

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Strict RSI(2) Oversold Entry Check
        # ORIGINAL INTENT: Added prev_rsi2 to catch delayed entries on old dips.
        # REASON FOR CHANGE: Triggered 118 choppy entries on stale momentum. Restoring 51cb247
        # strict entry condition ensures only pristine, active oversold dips trigger signals.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # prev_bar = df.iloc[-2]
        # prev_rsi2 = float(prev_bar.get("rsi2", 50.0))
        # is_oversold_dip = (prev_rsi2 <= p["rsi2_entry"]) or (rsi2 <= p["rsi2_entry"])
        # ...
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-14]: Enforce Volatile Regime Skip & Higher-Low Stabilization (P1-16)
        # ORIGINAL INTENT: Evaluated rsi2 <= 5.0 without volatile regime gate or candle stabilization,
        # buying freefall knife dips during market panic.
        # REASON FOR CHANGE: Enforce stabilization (last bar low > prev bar low) and skip volatile regimes
        # per 60-day ledger findings (PF 0.36 in panic tapes).
        # SAFE ROLLBACK: Previous entry condition preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if rsi2 <= p["rsi2_entry"] and close > vwap_now and not structural_downtrend and is_green:
        #     stop = close - p["atr_stop_mult"] * effective_atr
        #     normal_risk = p["atr_stop_mult"] * atr
        #     return Signal(...)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Volatile regime derisks in the pipeline (was a hard skip).
        # Counter-regime dip-buys derisk via floored regime weight.
        from datetime import time as _time
        _now_t = now_et.time()
        if _now_t < _time.fromisoformat(str(p.get("start_time", "10:00"))):
            return None
        if _now_t > _time.fromisoformat(str(p.get("end_time", "14:30"))):
            return None

        prev_bar = df.iloc[-2] if len(df) >= 2 else last
        stabilized_long = not p.get("require_stabilization", True) or float(last["low"]) >= float(prev_bar["low"])
        stabilized_short = not p.get("require_stabilization", True) or float(last["high"]) <= float(prev_bar["high"])
        # Trigger/confirmation split (participation wiring): requiring
        # RSI(2)<=5 AND a green, higher-low bar on the SAME bar is
        # near-impossible -- a green close lifts Wilder RSI(2) (alpha
        # 0.5) far above 5, so the strategy emitted ~zero signals in
        # benchmarks (0/16k simulated bars met the full conjunction;
        # green+stabilized killed 834/835 RSI extremes). The extreme
        # may print on the prior bar; this bar is the reversal
        # confirmation. Mirror for the short probe.
        _prev_rsi2_raw = prev_bar.get("rsi2") if hasattr(prev_bar, "get") else None
        prev_rsi2 = float(_prev_rsi2_raw) if pd.notna(_prev_rsi2_raw) else rsi2
        if not math.isfinite(prev_rsi2):
            prev_rsi2 = rsi2
        trigger_rsi2_long = min(rsi2, prev_rsi2)
        trigger_rsi2_short = max(rsi2, prev_rsi2)

        # Long Entry: RSI2 Oversold in an uptrend, with green reversal & higher low
        # Proximity to VWAP: prevent buying extended post-reclaim tops (P1-16)
        # Rising-EMA50 trend definition: EMA50 higher than ema_slope_lookback
        # bars ago (long) / lower (short). Both the slope param and the
        # EMA50 itself were previously unread at entry.
        ema50_now = float(last["ema50"])
        _slope_lb = max(1, int(p.get("ema_slope_lookback", 15) or 15))
        ema50_then = (float(df["ema50"].iloc[-1 - _slope_lb])
                      if len(df) > _slope_lb and pd.notna(df["ema50"].iloc[-1 - _slope_lb])
                      else ema50_now)
        ema50_rising = ema50_now > ema50_then
        ema50_falling = ema50_now < ema50_then

        # Longer-context scoring (derisk, never ban): a dip-buy below
        # EMA50, or below the daily SMA20 (proxy for the Connors
        # SMA200 trend filter until a daily SMA200 is plumbed through),
        # is fighting the bigger trend, so it trades smaller and scores
        # lower. Mirror for shorts: above the daily SMA20 fights drift.
        # Unknown daily_sma20 (None) is neutral, not a penalty.
        _daily_sma20 = getattr(ctx, "daily_sma20", None)
        try:
            _daily_sma20 = float(_daily_sma20) if _daily_sma20 is not None else None
        except (TypeError, ValueError):
            _daily_sma20 = None
        if _daily_sma20 is not None and not (_daily_sma20 > 0):
            _daily_sma20 = None

        def _context_derisk(is_long: bool) -> tuple[float, float, str]:
            mult, conf_adj, notes = 1.0, 0.0, []
            if is_long and close < ema50_now:
                mult *= 0.60
                conf_adj -= 0.05
                notes.append("below EMA50 x0.60")
            if _daily_sma20 is not None:
                if is_long and close < _daily_sma20:
                    mult *= 0.70
                    conf_adj -= 0.05
                    notes.append("below daily SMA20 x0.70")
                elif not is_long and close > _daily_sma20:
                    mult *= 0.70
                    conf_adj -= 0.05
                    notes.append("above daily SMA20 x0.70")
            return mult, conf_adj, ("; " + ", ".join(notes)) if notes else ""

        vwap_stretch_ok = (close - vwap_now) <= 1.0 * effective_atr
        if trigger_rsi2_long <= p["rsi2_entry"] and close > vwap_now and ema50_rising and vwap_stretch_ok and not structural_downtrend and is_green and stabilized_long:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap_now, effective_atr, OrderSide.BUY, max_stretch_atr=3.5)
            if not is_sound:
                return None
            # min_stop_pct is a floor on stop distance (cushion vs noise).
            stop_dist = max(p["atr_stop_mult"] * effective_atr,
                            close * float(p.get("min_stop_pct", 0.0035) or 0.0))
            stop = close - stop_dist
            _ctx_mult, _ctx_conf, _ctx_note = _context_derisk(is_long=True)
            _size_mult = max(0.30, min(1.0, _ctx_mult))
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=round(max(0.40, min(0.8, 0.55 + (p["rsi2_entry"] - trigger_rsi2_long) * 0.04 + _ctx_conf)), 4),
                strategy=self.name,
                reason=f"RSI(2) {trigger_rsi2_long:.1f} dip above VWAP (Green Reversal){_ctx_note}, size x{_size_mult:.2f}",
                price=close,
                stop_loss=round(stop, 4),
                take_profit=round(close + p["reward_risk"] * (close - stop), 4),  # true R:R vs actual stop
                dynamic_size_multiplier=round(_size_mult, 4),
            )
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-13]: Gate RSI(2) Short Entry with enable_short=False Default
        # ORIGINAL INTENT: Unconditionally allowed short entries on rsi2 >= 95.
        # REASON FOR CHANGE: Forensic audit proved that opening volatility spikes triggered rogue
        # shorts against top market gappers (e.g., MU short at 9:32 AM, -$363 loss), which locked out
        # the engine from capturing the subsequent +$1,510 intraday ORB trend. Restoring the proven
        # enable_short=False default protects dip-buying capital and allows runners to flourish.
        # SAFE ROLLBACK: Previous ungated condition preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # short_entry_thresh = 100 - p["rsi2_entry"]
        # if rsi2 >= short_entry_thresh and close < vwap_now and not structural_uptrend and is_red:
        #     stop = close + p["atr_stop_mult"] * effective_atr
        #     normal_risk = p["atr_stop_mult"] * atr
        #     return Signal(...)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if p.get("enable_short", True):
            # Mirrored short probe: RSI(2) spike extreme below VWAP and
            # EMA50 with EMA50 falling, red + stabilized (lower high).
            short_entry_thresh = float(p.get("rsi2_short_entry", 95.0) or 95.0)
            vwap_stretch_short_ok = (vwap_now - close) <= 1.0 * effective_atr
            if trigger_rsi2_short >= short_entry_thresh and close < vwap_now and close < ema50_now and ema50_falling and vwap_stretch_short_ok and not structural_uptrend and is_red and stabilized_short:
                is_sound, _ = _entry_location_assessment(symbol, close, vwap_now, effective_atr, OrderSide.SELL, max_stretch_atr=3.5)
                if not is_sound:
                    return None
                stop_dist = max(p["atr_stop_mult"] * effective_atr,
                                close * float(p.get("min_stop_pct", 0.0035) or 0.0))
                stop = close + stop_dist
                _ctx_mult, _ctx_conf, _ctx_note = _context_derisk(is_long=False)
                # Base derisk 0.40x: probe size against upward drift,
                # context derisk on top, floored at 0.30.
                _base_mult = float(p.get("short_size_multiplier", 0.40) or 0.40)
                _size_mult = max(0.30, min(1.0, _base_mult * _ctx_mult))
                return Signal(
                    symbol=symbol,
                    action=SignalAction.ENTER_SHORT,
                    confidence=round(max(0.40, min(0.8, 0.50 + (trigger_rsi2_short - short_entry_thresh) * 0.04 + _ctx_conf)), 4),
                    strategy=self.name,
                    reason=f"RSI(2) {trigger_rsi2_short:.1f} spike below VWAP/EMA50 (Red Reversal probe){_ctx_note}, size x{_size_mult:.2f}",
                    price=close,
                    stop_loss=round(stop, 4),
                    take_profit=round(close - p["reward_risk"] * (stop - close), 4),  # true R:R vs actual stop
                    dynamic_size_multiplier=round(_size_mult, 4),
                )
        # =============================================================================

        return None
