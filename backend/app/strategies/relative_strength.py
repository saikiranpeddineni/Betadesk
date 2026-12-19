"""Relative Strength Strategy - Event Driven.

Trades the RELATIVE_LAG event type.
Looks for an asset that is lagging the market but starting to catch up.
"""

from __future__ import annotations

import math
from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment
from app.strategies.events import EventType, rth_session_bars

ET = ZoneInfo("America/New_York")

@register
class RelativeStrength(Strategy):
    name = "relative_strength"
    description = "Trades RELATIVE_LAG events when an asset diverges from the sector."

    is_breakout = False
    evaluation_horizons = ["close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 0.80,
        Regime.RANGE: 0.50,
        Regime.VOLATILE: 0.90,
    }
    default_params = {
        "reward_risk": 2.5,
        # Stop geometry (2026-12-11): atr_stop_mult is the base stop
        # distance in ATRs; long/short overrides refine it per side
        # (longs were the losing side, so their default stop is
        # tighter). Precedence: explicit side mult > explicit
        # atr_stop_mult > side default -- see _stop_mult.
        "atr_stop_mult": 1.5,
        "long_atr_stop_mult": 1.25,
        "short_atr_stop_mult": 1.5,
        # Volume participation targets. These are no longer cliffs:
        # below target the signal still emits, derisked on a curve
        # floored at 0.30 (no halts/bans/vetoes). Shorts were
        # profitable (+$444) so their participation bar is lower
        # than longs' (-$1,283).
        "vol_z_min": 1.0,
        "long_vol_z_min": 1.5,
        "short_vol_z_min": 1.0,
        "skip_volatile_regime": True,   # divergence fades in panic tapes
        "long_rs_min": 0.85,            # RS longs -$1,283 vs shorts +$444
        "short_rs_max": 0.20,
        # Symmetric VWAP band in ATR units, mirroring events.py:
        # long dist in [-tol, +cap], short dist in [-cap, +tol].
        # Beyond cap (reclaim already extended) derisks, not vetoes;
        # max_stretch_atr remains the hard entry-location guard.
        "long_vwap_tolerance_atr": 0.5,  # near-reclaim ok, deep lag below VWAP no
        "short_vwap_tolerance_atr": 0.5,  # near-loss ok, still far above VWAP no
        "vwap_reclaim_cap_atr": 1.0,     # full size up to here, derisk beyond
        "max_stretch_atr": 3.5,
        # RS-decay scale-out: halve when rs decays through 0.5
        # (long rs<=level / short rs>=level) after the min hold.
        "rs_decay_exit_level": 0.5,
        "rs_decay_min_hold_minutes": 15.0,
        "start_time": "10:00",
        "end_time": "13:30",
        "entry_cutoff_time": "13:30",  # preset sets this; must exist in defaults or validation drops it
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        # Remember which params were explicitly overridden so an
        # explicit atr_stop_mult is not shadowed by side defaults.
        self._explicit_params = set(params or {})
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()
        self._scaled_out: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()
        self._scaled_out.clear()

    # -- graded confidence / derisk helpers (no cliffs) ----------------
    def _stop_mult(self, is_long: bool) -> float:
        # Precedence: customized side mult > customized atr_stop_mult >
        # side default. Value-vs-default checks keep a full-dict DB
        # params save (every key present at default) from letting an
        # uncustomized side default shadow a customized atr_stop_mult,
        # while a subset preset setting only atr_stop_mult still wins
        # over the side default.
        side_key = "long_atr_stop_mult" if is_long else "short_atr_stop_mult"
        side_val = float(self.params.get(side_key) or 0.0)
        atr_val = float(self.params.get("atr_stop_mult") or 0.0)
        side_custom = (side_key in self._explicit_params
                       and side_val != float(self.default_params[side_key]))
        atr_custom = ("atr_stop_mult" in self._explicit_params
                      and atr_val != float(self.default_params["atr_stop_mult"]))
        if side_custom:
            mult = side_val
        elif atr_custom or ("atr_stop_mult" in self._explicit_params
                            and side_key not in self._explicit_params):
            mult = atr_val
        else:
            mult = side_val or atr_val or 1.5
        return mult if math.isfinite(mult) and mult > 0 else 1.5

    def _vol_target(self, is_long: bool) -> float:
        # Same precedence as _stop_mult: customized side > customized
        # generic > side default. The old max(side, generic) meant
        # tuning vol_z_min (the self-tune registry key) below the side
        # default, or long_vol_z_min below the generic default, never
        # reached the live derisk curve.
        side_key = "long_vol_z_min" if is_long else "short_vol_z_min"
        side = float(self.params.get(side_key, 1.0) or 1.0)
        generic = float(self.params.get("vol_z_min", 1.0) or 1.0)
        side_custom = (side_key in self._explicit_params
                       and side != float(self.default_params[side_key]))
        generic_custom = ("vol_z_min" in self._explicit_params
                          and generic != float(self.default_params["vol_z_min"]))
        if side_custom:
            target = side
        elif generic_custom or ("vol_z_min" in self._explicit_params
                                and side_key not in self._explicit_params):
            target = generic
        else:
            target = side
        return max(target, 0.1) if math.isfinite(target) else 1.0

    def _confidence_and_derisk(self, is_long: bool, rs_score: float,
                               vol_z: float | None,
                               dist_vwap_atr: float) -> tuple[float, float]:
        """(confidence, dynamic_size_multiplier), both graded.

        Confidence rises with RS extremity |rs-0.5| and participation;
        the long base sits below the short base (DB: longs -$1,283,
        shorts +$444). Volume below target and VWAP distance beyond
        the reclaim cap shrink size on curves floored at 0.30 instead
        of vetoing the trade.
        """
        extremity = min(1.0, abs(min(1.0, max(0.0, rs_score)) - 0.5) * 2.0)
        target = self._vol_target(is_long)
        if vol_z is None or not math.isfinite(vol_z):
            vol_ratio = 0.5          # unknown participation: half credit
            vol_derisk = 0.70
        else:
            vol_ratio = vol_z / target
            vol_derisk = (1.0 if vol_ratio >= 1.0
                          else max(0.30, 0.30 + 0.70 * max(0.0, vol_ratio)))
        base = 0.55 if is_long else 0.65
        confidence = base + 0.25 * extremity
        confidence += 0.05 * max(-1.0, min(1.0, vol_ratio - 1.0))
        confidence = max(0.45, min(0.92, confidence))

        cap = float(self.params.get("vwap_reclaim_cap_atr", 1.0) or 1.0)
        excess = abs(dist_vwap_atr) - cap
        vwap_derisk = 1.0 if excess <= 0 else max(0.30, 1.0 - 0.25 * excess)
        derisk = max(0.30, min(1.0, vol_derisk * vwap_derisk))
        return round(confidence, 4), round(derisk, 4)

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty:
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last_row = df.iloc[-1]
        close_px = float(last_row["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Exit) ---
        # Runs even when event/facts are absent: EOD flatten and the
        # RS-decay scale-out must not depend on entry classification.
        # ctx.rs_score is populated by the engine from scanner meta
        # when the symbol is in the scanned pool; when it is None the
        # decay check simply skips (SL/TP + EOD still protect).
        if ctx.position is not None and ctx.position.strategy == self.name:
            self._note_own_position(symbol)
            # EOD Exit
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Exit (was hardcoded time(15, 55))
            # [PREVIOUS CODE - PRESERVED]:
            # if now_time >= time(15, 55):
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="End of day exit (15:55 ET)", price=close_px
            #     )
            # [NEW CODE]:
            if self.is_eod_bar(df.index[-1]):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit", price=close_px
                )
            # RS-decay scale-out: the lag thesis is rs extremity; once
            # rs decays through 0.5 the catch-up edge is gone, so bank
            # half (once, after a min hold) and let SL/TP/EOD run the
            # rest. Risk-reducing only -- never blocks anything.
            rs = ctx.rs_score
            key = (symbol.upper(), today)
            # Re-emit while qty is unreduced: the engine suppresses
            # scale-outs below +1.0R peak, which a decayed (often
            # losing) lag trade rarely reaches, so mark-and-never-retry
            # made this exit a dead branch live. Execution is proven
            # by partial_exit_hit / qty below initial; the engine's
            # one-partial guard prevents a second bank after a fill.
            _initial = ctx.position.initial_qty
            _profit = ((close_px - ctx.position.avg_entry_price)
                       if ctx.position.qty > 0
                       else (ctx.position.avg_entry_price - close_px))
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
                or (key in self._scaled_out and _profit >= float(_risk))
            )
            if (rs is not None and math.isfinite(rs)
                    and not _already_banked):
                level = float(self.params.get("rs_decay_exit_level", 0.5) or 0.5)
                decayed = ((ctx.position.qty > 0 and rs <= level)
                           or (ctx.position.qty < 0 and rs >= level))
                if decayed:
                    opened_at = getattr(ctx.position, "opened_at", None)
                    try:
                        hold_min = (ctx.now - opened_at).total_seconds() / 60.0
                    except (TypeError, AttributeError):
                        hold_min = 999.0  # unknown age: risk reduction allowed
                    min_hold = float(self.params.get(
                        "rs_decay_min_hold_minutes", 15.0) or 0.0)
                    if hold_min >= min_hold:
                        self._scaled_out.add(key)
                        return Signal(
                            symbol=symbol, action=SignalAction.SCALE_OUT_HALF,
                            confidence=0.9, strategy=self.name,
                            reason=(f"RS decay scale-out: rs {rs:.2f} through "
                                    f"{level:.2f} after {hold_min:.0f}m hold"),
                            price=close_px,
                        )
            # Normal exits handled by SL/TP in this strategy
            return None

        if ctx.event_type is None or ctx.facts is None:
            return None

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Strict RELATIVE_LAG Entry & Exit Rules
        # ORIGINAL INTENT: Relaxed RS threshold to 0.65/0.35, used 20-bar lookback, allowed above-VWAP, and used trailing stops.
        # REASON FOR CHANGE: Generated 84 noisy trades instead of 4 disciplined catchup setups.
        # Restoring 51cb247 criteria (RS > 0.8, dist_vwap < 0, 30-bar lookback, fixed TP) eliminates false breakouts.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not self._entry_allowed(ctx, symbol, today):
        #     return None
        # lookback = min(len(df) - 1, 20)
        # ...
        # if ctx.rs_score is not None and ctx.rs_score >= 0.65 and close_px > local_high:
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-14]: Unify Re-Entry Policy & Fix Lookback (P1-16, P1-17)
        # ORIGINAL INTENT: (symbol, today) in self._traded permanently blocked same-day re-entry,
        # and iloc[-30:-1] yielded only 29 closed bars.
        # REASON FOR CHANGE: Enforce single canonical re-entry owner via _entry_allowed, and look back
        # full 30 closed bars (-31:-1) excluding current forming bar.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (symbol, today) in self._traded:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if ctx.position is not None:
            # Another strategy holds this symbol: never generate an entry
            # against its position; just drop our stale per-trade state.
            self._clear_flat_state(symbol)
            return None
        self._clear_flat_state(symbol)

        if not self._entry_allowed(ctx, symbol, today):
            return None
        # Log-driven cutoff 2026-12-11: no late-morning/midday entries.
        # Both keys exist in default_params, so `end_time or cutoff`
        # ignored a payload setting only entry_cutoff_time; the
        # earlier of the two is the effective cutoff.
        _ends = [time.fromisoformat(str(v)) for v in
                 (self.params.get("end_time"), self.params.get("entry_cutoff_time")) if v]
        if _ends and now_time >= min(_ends):
            return None
        # =============================================================================

        if ctx.event_type != EventType.RELATIVE_LAG:
            return None

        # =============================================================================
        # [MODIFIED 2026-10-14]: Require Volume Participation & Skip Volatile Regime (P1-16 / Finding 6)
        # ORIGINAL INTENT: Read vol_z from facts but never enforced it against vol_z_min, allowing
        # entries with zero institutional participation or during market panic.
        # REASON FOR CHANGE: Enforce vol_z >= vol_z_min (default 1.0) and skip Regime.VOLATILE to avoid
        # low-volume drift traps and panic tape losses.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # vol_z = ctx.facts.volume_z
        # dist_vwap = ctx.facts.distance_from_vwap_pct
        # atr = float(last_row.get("atr14", close_px * 0.015))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Volatile regime derisks in the pipeline (was a hard skip).

        # Participation is graded, not a cliff (2026-12-11): low vol_z
        # derisks via _confidence_and_derisk instead of vetoing.
        # Volatile regime likewise derisks in the pipeline.
        vol_z = ctx.facts.volume_z
        # No fabricated ATR/VWAP on an unenriched frame (missing
        # columns defaulted atr=1.5% of price / vwap=close and sized
        # a stop off invented inputs).
        _atr_raw = last_row.get("atr14")
        _vwap_raw = last_row.get("vwap")
        atr = float(_atr_raw) if pd.notna(_atr_raw) else float("nan")
        vwap_val = float(_vwap_raw) if pd.notna(_vwap_raw) else float("nan")
        if not (math.isfinite(close_px) and close_px > 0 and math.isfinite(atr) and atr > 0
                and math.isfinite(vwap_val) and vwap_val > 0):
            return None  # NaN atr/vwap would emit a Signal with a NaN stop
        dist_vwap_atr = (close_px - vwap_val) / atr
        # =============================================================================

        # Local 30-bar high/low for breakout confirmation, scoped to
        # today's RTH bars: an unfiltered iloc[-31:-1] reaches into
        # premarket/prior-session extremes whenever bars are missing
        # (illiquid name, halt), so the "local" breakout level could
        # be yesterday's high. Fall back to the raw slice only when
        # today has too few RTH bars to define a local range.
        _today_rth, _ = rth_session_bars(df)
        if len(_today_rth) >= 6:
            local_df = _today_rth.iloc[-31:-1] if len(_today_rth) > 1 else _today_rth.iloc[0:0]
        else:
            local_df = df.iloc[-31:-1]
        if local_df.empty:
            return None

        local_high = float(local_df["high"].max())
        local_low = float(local_df["low"].min())

        _start = self.params.get("start_time")
        if _start and now_time < time.fromisoformat(str(_start)):
            return None
        if ctx.rs_score is None or not math.isfinite(ctx.rs_score):
            return None
        reward_risk = float(self.params.get("reward_risk", 2.5) or 2.5)
        max_stretch = float(self.params.get("max_stretch_atr", 3.5) or 3.5)
        # Day gate consumed via mark_traded(symbol, today) on engine
        # order approval (note_entry_result), not at signal time.

        # Long setup: strong RS, lagged name reclaiming VWAP (dist in
        # [-tol, +cap] ATR; beyond cap derisks) and breaking local high.
        long_tol = float(self.params.get("long_vwap_tolerance_atr", 0.5) or 0.5)
        if (ctx.rs_score > float(self.params.get("long_rs_min", 0.85))
                and dist_vwap_atr >= -long_tol and close_px > local_high):
            is_sound, _ = _entry_location_assessment(
                symbol, close_px, vwap_val, atr, OrderSide.BUY,
                max_stretch_atr=max_stretch)
            if not is_sound:
                return None
            confidence, derisk = self._confidence_and_derisk(
                True, ctx.rs_score, vol_z, dist_vwap_atr)
            stop_dist = self._stop_mult(True) * atr
            variant = "reclaim" if dist_vwap_atr >= 0 else "lag"
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=(f"RELATIVE_LAG {variant}: RS {ctx.rs_score:.2f}, "
                        f"dist_vwap {dist_vwap_atr:+.2f} ATR, vol_z "
                        f"{vol_z if vol_z is None else round(float(vol_z), 2)}, "
                        f"derisk {derisk:.2f}, breaking local high"),
                price=close_px,
                stop_loss=round(close_px - stop_dist, 4),
                take_profit=round(close_px + stop_dist * reward_risk, 4),
                dynamic_size_multiplier=derisk,
            )

        # Short setup (mirror): weak RS, name losing VWAP (dist in
        # [-cap, +tol] ATR; beyond cap derisks) and breaking local low.
        # Previously dist_vwap>0 with no cap let shorts chase far above
        # VWAP and blocked the completed VWAP-loss variant entirely.
        short_tol = float(self.params.get("short_vwap_tolerance_atr", 0.5) or 0.5)
        if (ctx.rs_score < float(self.params.get("short_rs_max", 0.2))
                and dist_vwap_atr <= short_tol and close_px < local_low):
            is_sound, _ = _entry_location_assessment(
                symbol, close_px, vwap_val, atr, OrderSide.SELL,
                max_stretch_atr=max_stretch)
            if not is_sound:
                return None
            confidence, derisk = self._confidence_and_derisk(
                False, ctx.rs_score, vol_z, dist_vwap_atr)
            stop_dist = self._stop_mult(False) * atr
            variant = "vwap-loss" if dist_vwap_atr <= 0 else "lag"
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=(f"RELATIVE_LAG {variant}: RS {ctx.rs_score:.2f}, "
                        f"dist_vwap {dist_vwap_atr:+.2f} ATR, vol_z "
                        f"{vol_z if vol_z is None else round(float(vol_z), 2)}, "
                        f"derisk {derisk:.2f}, breaking local low"),
                price=close_px,
                stop_loss=round(close_px + stop_dist, 4),
                take_profit=round(close_px - stop_dist * reward_risk, 4),
                dynamic_size_multiplier=derisk,
            )

        return None
        # =============================================================================
