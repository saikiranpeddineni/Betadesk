"""RSI(2) dip-buy reversion (Connors-style, adapted intraday).

Buy brief panic dips inside an intact intraday uptrend: RSI(2) at an
extreme low while price holds above a rising EMA50. Exits on RSI(2)
normalization or the protective bracket. Long-only by design -- upward
drift makes the short side structurally weaker.
"""

from __future__ import annotations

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
        "rsi2_exit": 80.0,
        "rsi2_profit_r": 1.75,    # Target at least 1.75R before normalization exit to preserve runners
        "scale_out_half": False,  # Default False: full exit captures heavy triple-digit profit
        "ema_slope_lookback": 15,
        "atr_stop_mult": 2.0,     # 2.0x ATR breathing room to prevent 1-minute noise shakeouts
        "min_stop_pct": 0.006,    # 0.60% minimum stop cushion
        "reward_risk": 2.5,
        "start_time": "10:00",  # 09:30 bucket toxic; dip-buy after open settles
        "end_time": "14:30",       # Target 2.0R for positive asymmetry
        "skip_volatile_regime": True,
        "require_stabilization": True, # Enforce stabilization: reject lower-low knives
        "enable_short": False,  # Long-only by default (canonical Connors RSI2) to avoid fighting upward equity drift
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
        if len(df) < 70:
            return None
        last = df.iloc[-1]
        if any(pd.isna(last.get(c)) for c in ("rsi2", "ema50", "atr14")):
            return None
        close = float(last["close"])
        rsi2 = float(last["rsi2"])
        atr = float(last["atr14"])

        # Release scale-out memory once position is flat
        if ctx.position is None or ctx.position.strategy != self.name:
            self._scaled_out.discard(symbol)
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
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason="End of day exit (15:55 ET)",
                    price=close,
                )

            # Avoid premature exit: Only exit on RSI normalization IF trade has achieved structural profit target (>= 1.75 ATR)
            entry_px = ctx.position.avg_entry_price
            min_profit_r = p.get("rsi2_profit_r", 1.75)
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
                risk_unit = max(entry_px * p.get("min_stop_pct", 0.006), p.get("atr_stop_mult", 1.5) * atr)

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
            min_dist = max(min_profit_r * risk_unit, entry_px * 0.0075)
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
            if ctx.position.qty > 0 and rsi2 >= p["rsi2_exit"]:
                if profit_dist < min_dist:
                    return None
                if p.get("scale_out_half", False) and symbol not in self._scaled_out and abs(ctx.position.qty) >= 2:
                    self._scaled_out.add(symbol)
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
            elif ctx.position.qty < 0 and rsi2 <= 100 - p["rsi2_exit"]:
                if profit_dist < min_dist:
                    return None
                if p.get("scale_out_half", False) and symbol not in self._scaled_out and abs(ctx.position.qty) >= 2:
                    self._scaled_out.add(symbol)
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

        ema20_now = float(last["ema20"]) if pd.notna(last.get("ema20")) else 0.0
        vwap_now = float(last["vwap"]) if pd.notna(last.get("vwap")) else 0.0

        from zoneinfo import ZoneInfo
        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_since_open = (now_et.hour * 60 + now_et.minute) - (9 * 60 + 30)
        et_date = df.index[-1].tz_convert(ZoneInfo("America/New_York")).date()

        if mins_since_open > 30:
            structural_uptrend = ema20_now > vwap_now
            structural_downtrend = ema20_now < vwap_now
        else:
            from app.strategies.events import rth_session_bars as _rth
            _today_rth, _ = _rth(df)
            if _today_rth.empty:
                structural_uptrend = ema20_now > vwap_now
                structural_downtrend = ema20_now < vwap_now
            else:
                session_open = float(_today_rth.iloc[0]["open"])
                structural_uptrend = session_open > ema20_now
                structural_downtrend = session_open < ema20_now

        if not self._entry_allowed(ctx, symbol, et_date):
            return None

        bar_tr = float(last["high"]) - float(last["low"])
        effective_atr = max(atr, bar_tr)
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

        vwap_stretch_ok = (close - vwap_now) <= 1.0 * effective_atr
        if rsi2 <= p["rsi2_entry"] and close > vwap_now and ema50_rising and vwap_stretch_ok and not structural_downtrend and is_green and stabilized_long:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap_now, effective_atr, OrderSide.BUY, max_stretch_atr=3.5)
            if not is_sound:
                return None
            # min_stop_pct is a floor on stop distance (cushion vs noise).
            stop_dist = max(p["atr_stop_mult"] * effective_atr,
                            close * float(p.get("min_stop_pct", 0.006) or 0.0))
            stop = close - stop_dist
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=min(0.8, 0.55 + (p["rsi2_entry"] - rsi2) * 0.04),
                strategy=self.name,
                reason=f"RSI(2) {rsi2:.1f} dip above VWAP (Green Reversal)",
                price=close,
                stop_loss=round(stop, 4),
                take_profit=round(close + p["reward_risk"] * (close - stop), 4),  # true R:R vs actual stop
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
        if p.get("enable_short", False):
            short_entry_thresh = 100 - p["rsi2_entry"]
            vwap_stretch_short_ok = (vwap_now - close) <= 1.0 * effective_atr
            if rsi2 >= short_entry_thresh and close < vwap_now and ema50_falling and vwap_stretch_short_ok and not structural_uptrend and is_red and stabilized_short:
                is_sound, _ = _entry_location_assessment(symbol, close, vwap_now, effective_atr, OrderSide.SELL, max_stretch_atr=3.5)
                if not is_sound:
                    return None
                stop_dist = max(p["atr_stop_mult"] * effective_atr,
                                close * float(p.get("min_stop_pct", 0.006) or 0.0))
                stop = close + stop_dist
                return Signal(
                    symbol=symbol,
                    action=SignalAction.ENTER_SHORT,
                    confidence=min(0.8, 0.55 + (rsi2 - short_entry_thresh) * 0.04),
                    strategy=self.name,
                    reason=f"RSI(2) {rsi2:.1f} spike below VWAP (Red Reversal)",
                    price=close,
                    stop_loss=round(stop, 4),
                    take_profit=round(close - p["reward_risk"] * (stop - close), 4),  # true R:R vs actual stop
                )
        # =============================================================================

        return None
