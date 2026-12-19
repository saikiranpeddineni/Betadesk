"""Trend Pullback / EMA Cloud Strategy.

Buys pullbacks in established trends instead of chasing breakouts.
Waits for price to dip into the EMA20/EMA50 value zone on low volume,
then enters on a rejection wick candle. High R:R (typically 2.5â€“3.5R).
"""

from __future__ import annotations

import math
from datetime import datetime, time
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
        "max_stop_atr": 1.25,     # swing stop capped at 1.25 ATR (see _emit)
        # Bank 1/3 at 1.2R (reachable: avg win must pay vs avg loss;
        # 1.5-3R scale-outs were rarely reached, wins decay-banked
        # tiny while losses ran full stop), runner keeps 2/3.
        "reward_risk": 1.2,
        "trail_risk_frac": 0.75,  # trail distance as a fraction of initial risk (< 1R)
        "trail_atr_cap": 0.9,     # ... and at most this many ATR
        "stop_atr_buffer": 0.25,  # ATR buffer beyond pullback swing extreme
        "start_time": "10:15",    # active after morning ORB expansion window
        "end_time": "14:30",
        # =============================================================================
        # [MODIFIED 2026-12-18]: Add opt-in block_counter_spy_vwap default param
        # ORIGINAL INTENT: trend_pullback had no hard counter-SPY VWAP gate default.
        # REASON FOR CHANGE: Support preset-driven counter-SPY VWAP filtering (default False).
        # SAFE ROLLBACK: Leave False (default); prior closing lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "entry_cutoff_time": "14:30",  # preset sets this; must exist in defaults
        # }
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "entry_cutoff_time": "14:30",  # preset sets this; must exist in defaults
        "block_counter_spy_vwap": False,
    }
    # =============================================================================
    # =============================================================================

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # Base clamps reward_risk/max_stop_atr/stop_atr_buffer/time only.
        # Bound the rest so a stale payload cannot invert the setup
        # (min_wick_ratio>1, trail<=0, min_er20>1 starving entries).
        _bounds = {"min_er20": (0.0, 1.0), "max_vol_z": (-2.0, 10.0),
                   "min_wick_ratio": (0.0, 1.0),
                   "trail_risk_frac": (0.1, 2.0), "trail_atr_cap": (0.1, 3.0)}
        for _k, (_lo, _hi) in _bounds.items():
            _v = self.params.get(_k)
            if _v is not None:
                self.params[_k] = max(_lo, min(_hi, float(_v)))
        self._traded: set[tuple[str, object]] = set()
        self._vwap_fade_count: dict[str, int] = {}
        self._max_qty_seen: dict[str, float] = {}
        self._pos_first_seen: dict[str, datetime] = {}
        self._last_emit: dict[tuple[str, bool], object] = {}

    def reset(self) -> None:
        self._traded.clear()
        self._vwap_fade_count.clear()
        self._fade_bars.clear()
        self._last_emit.clear()
        # Base target lifecycle state (was not cleared here, unlike
        # momentum/bear): stale pending target/risk survived a reset.
        self._pending_targets.clear()
        self._target_state.clear()
        self._entry_risk.clear()
        self._max_qty_seen.clear()
        self._pos_first_seen.clear()

    def _clear_own_state(self, symbol: str) -> None:
        self._clear_flat_state(symbol)
        for _d in (self._max_qty_seen, self._pos_first_seen):
            _d.pop(symbol.upper(), None)
            _d.pop(symbol, None)

    def _note_qty(self, symbol: str, qty: float,
                  initial: float | None) -> bool:
        """True if already reduced by an engine/broker partial. Engine
        initial_qty is the lot's CURRENT qty, so qty<initial_qty misses
        reductions; max observed qty does not."""
        sym = symbol.upper()
        seen = self._max_qty_seen.get(sym, 0.0)
        ref = max(seen, abs(initial) if initial else 0.0)
        reduced = ref > 0 and abs(qty) < ref * 0.99
        self._max_qty_seen[sym] = max(seen, abs(qty))
        return reduced

    def _age_mins(self, ctx: StrategyContext, symbol: str) -> float:
        """Age robust to bogus opened_at (rebuilt Alpaca positions get
        opened_at=now every call -> fade incubation never expires;
        future opened_at must not bypass it). First-seen is the floor."""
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

    # -- quality scoring helpers (derisks, never vetoes) -------------------
    @staticmethod
    def _slope_atr(df: pd.DataFrame, col: str, atr: float, bars: int = 5) -> float:
        """EMA slope over `bars` bars in ATR units; 0 when unavailable."""
        if col not in df.columns or atr <= 0 or len(df) < 2:
            return 0.0
        series = df[col].dropna()
        if len(series) < 2:
            return 0.0
        look = min(bars, len(series) - 1)
        return float(series.iloc[-1] - series.iloc[-1 - look]) / atr

    @staticmethod
    def _clamp(value: float, lo: float, hi: float) -> float:
        if value != value:  # NaN: derisk to the floor, never hi
            return lo
        return max(lo, min(hi, value))

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        sym = symbol.upper()
        _pos = ctx.position
        _own = _pos is not None and _pos.qty != 0 and _pos.strategy == self.name
        if not _own:
            self._clear_own_state(symbol)
            if _pos is not None and _pos.qty != 0:
                return None
        if df is None or len(df) == 0 or not isinstance(df.index, pd.DatetimeIndex):
            return None
        if df.index.tz is None:
            df = df.copy()
            df.index = df.index.tz_localize(ET)
        last_row = df.iloc[-1]

        def _fin(col, row=last_row):
            try:
                v = float(row.get(col))
            except (TypeError, ValueError):
                return None
            return v if math.isfinite(v) else None

        # Early exit management for open positions (VWAP Trailing Runner)
        if _own:
            self._note_own_position(symbol)
            already_reduced = self._note_qty(
                symbol, ctx.position.qty, ctx.position.initial_qty)
            now_time = df.index[-1].astimezone(ET).time()
            close_px = _fin("close")
            if close_px is None or close_px <= 0:
                close_px = float(_pos.market_price) if (
                    math.isfinite(float(_pos.market_price or 0))
                    and float(_pos.market_price or 0) > 0) else None
                if close_px is None:
                    return None
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Exit (was hardcoded time(15, 55))
            # [PREVIOUS CODE - PRESERVED]:
            # if now_time >= time(15, 55):
            #     return Signal(
            #         symbol=symbol,
            #         action=SignalAction.EXIT,
            #         confidence=1.0,
            #         strategy=self.name,
            #         reason="End of day exit (15:55 ET)",
            #         price=close_px,
            #     )
            # [NEW CODE]:
            if self.is_eod_bar(df.index[-1]):
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason="End of day exit",
                    price=close_px,
                )
            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            _atr = _fin("atr14")
            atr_val = _atr if (_atr is not None and _atr > 0) else close_px * 0.01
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
            #             self._vwap_fade_count[sym] = self._vwap_fade_count.get(sym, 0) + 1
            #         elif ctx.position.qty < 0 and close_px > (vwap + 0.5 * atr_val):
            #             self._vwap_fade_count[sym] = self._vwap_fade_count.get(sym, 0) + 1
            #         else:
            #             self._vwap_fade_count[sym] = 0
            #
            #         if self._vwap_fade_count.get(sym, 0) >= 2:
            #             return Signal(
            #                 symbol=symbol,
            #                 action=SignalAction.EXIT,
            #                 confidence=0.9,
            #                 strategy=self.name,
            #                 reason="Thesis invalidation (Close < VWAP - 0.5 ATR)",
            #                 price=close_px,
            #             )
            #     else:
            #         self._vwap_fade_count[sym] = 0
            # return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            profit_dist = (close_px - entry_px) if ctx.position.qty > 0 else (entry_px - close_px)
            has_runner = already_reduced or (profit_dist >= 0.80 * atr_val)

            # Once expanded into a runner or scaled out, do NOT kill on 1-min VWAP dips --
            # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            if not has_runner:
                trade_age_mins = self._age_mins(ctx, symbol)

                # 8-minute incubation period before checking VWAP fade + 3-bar confirmation with 0.85 ATR buffer
                if trade_age_mins >= 8.0:
                    vwap = _fin("vwap")
                    if vwap is None or vwap <= 0:
                        return None
                    long = ctx.position.qty > 0
                    faded = (close_px < vwap - 0.85 * atr_val if long
                             else close_px > vwap + 0.85 * atr_val)
                    if self._record_fade(sym, df.index[-1], long, faded) >= 3:
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason=("Thesis invalidation (Close < VWAP - 0.85 ATR)"
                                    if ctx.position.qty > 0 else
                                    "Thesis invalidation (Close > VWAP + 0.85 ATR)"),
                            price=close_px,
                        )
                else:
                    self._vwap_fade_count[sym] = 0
            return None
            # =============================================================================

        self._clear_own_state(symbol)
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

        # Required indicators, finite (inf passed the old isna check and
        # produced inf stops; atr14<=0 divided through quality scoring).
        _req = {c: _fin(c) for c in ("er20", "ema20", "ema50", "rsi14",
                                     "vol_z", "atr14", "close", "open",
                                     "high", "low")}
        if any(v is None for v in _req.values()):
            return None
        er20, ema20, ema50 = _req["er20"], _req["ema20"], _req["ema50"]
        rsi14, vol_z, atr14 = _req["rsi14"], _req["vol_z"], _req["atr14"]
        close_px, open_px = _req["close"], _req["open"]
        high_px, low_px = _req["high"], _req["low"]
        if atr14 <= 0 or ema50 <= 0 or close_px <= 0 or high_px < low_px:
            return None

        candle_range = max(high_px - low_px, 1e-6)

        # Trend strength: weak efficiency derisks proportionally instead
        # of vetoing (participation at reduced size).
        er_mult = 1.0
        if er20 < p["min_er20"]:
            er_mult = self._clamp(0.45 + 0.55 * max(0.0, er20) / max(float(p["min_er20"]), 1e-9),
                                  0.45, 1.0)

        _vw = _fin("vwap")
        vwap = _vw if (_vw is not None and _vw > 0) else None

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
        prev_low = (_fin("low", df.iloc[-2]) if len(df) >= 2 else None)
        prev_low = low_px if prev_low is None else prev_low
        prev_high = (_fin("high", df.iloc[-2]) if len(df) >= 2 else None)
        prev_high = high_px if prev_high is None else prev_high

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
        # Direction is setup identity (EMA20 vs EMA50); everything that
        # used to falsify it -- VWAP side, mover bias, leveraged-ETF macro,
        # EMA9 falling-knife -- now derisks instead of vetoing.
        spread_frac = abs(ema20 - ema50) / ema50 if ema50 > 0 else 0.0
        is_uptrend = ema20 > ema50
        is_downtrend = ema20 < ema50
        # Thin EMA separation = weak trend definition: scale down.
        spread_mult = self._clamp(0.6 + 0.4 * spread_frac / 0.0015, 0.6, 1.0)

        def _direction_mult(is_long: bool) -> tuple[float, list[str]]:
            mult = er_mult * spread_mult
            notes: list[str] = []
            if er_mult < 1.0:
                notes.append("weak-er")
            if spread_mult < 1.0:
                notes.append("thin-spread")
            if vwap is not None and ((is_long and close_px < vwap)
                                     or (not is_long and close_px > vwap)):
                mult *= 0.65
                notes.append("counter-vwap")
            # Leveraged-ETF macro shield -> derisk.
            _BULL_LEVERED = {"TQQQ", "SPXL", "SOXL", "UPRO", "TECL", "FAS", "QQQ", "SPY"}
            _BEAR_LEVERED = {"SQQQ", "SPXS", "SOXS", "SPXU", "TECS", "FAZ", "QID", "SDS"}
            spy_bias = getattr(ctx, "spy_vwap_bias", None)
            levered_adverse = (
                (spy_bias == "above" and ((not is_long and sym in _BULL_LEVERED)
                                          or (is_long and sym in _BEAR_LEVERED)))
                or (spy_bias == "below" and ((is_long and sym in _BULL_LEVERED)
                                             or (not is_long and sym in _BEAR_LEVERED))))
            if levered_adverse:
                mult *= 0.45
                notes.append("levered-macro")
            # Mover direction -> derisk (strong runner short / dump long).
            _mp = getattr(ctx, "mover_change_pct", 0.0)
            mover_pct = float(_mp) if (isinstance(_mp, (int, float))
                                       and math.isfinite(_mp)) else 0.0
            if not is_long and (getattr(ctx, "mover_bias", None) == "gainer"
                                or mover_pct >= 1.5
                                or (vwap is not None and close_px > vwap * 1.01)):
                mult *= 0.55
                notes.append("counter-mover")
            if is_long and (getattr(ctx, "mover_bias", None) == "loser"
                            or mover_pct <= -1.5
                            or (vwap is not None and close_px < vwap * 0.99)):
                mult *= 0.55
                notes.append("counter-mover")
            # EMA9 slope feature (replaces the dead falling-knife gate,
            # which required close<ema9<ema20 while the trigger required
            # close>=ema20, so it could never fire): adverse short-term
            # slope derisks, aligned slope restores full size.
            ema9_slope = self._slope_atr(df, "ema9", atr14, bars=5)
            signed_slope = ema9_slope if is_long else -ema9_slope
            ema9_mult = self._clamp(0.85 + 0.30 * signed_slope, 0.55, 1.0)
            ema9 = _fin("ema9")
            ema9 = close_px if ema9 is None else ema9
            if (is_long and close_px < ema9) or (not is_long and close_px > ema9):
                ema9_mult *= 0.85
            mult *= ema9_mult
            if ema9_mult < 0.99:
                notes.append(f"ema9-slope{ema9_mult:.2f}")
            # HTF proxy alignment: EMA50 slope + SPY VWAP side + price vs
            # daily SMA20, averaged into a multiplier (all adverse ~0.6,
            # neutral ~0.8, all aligned 1.0).
            htf_votes: list[float] = []
            ema50_slope = self._slope_atr(df, "ema50", atr14, bars=10)
            if ema50_slope != 0.0:
                htf_votes.append(self._clamp(
                    (ema50_slope if is_long else -ema50_slope) / 0.25, -1.0, 1.0))
            if spy_bias in ("above", "below"):
                aligned = (spy_bias == "above") == is_long
                htf_votes.append(1.0 if aligned else -1.0)
            daily_sma20 = getattr(ctx, "daily_sma20", None)
            if daily_sma20 and math.isfinite(float(daily_sma20)):
                aligned = (close_px >= float(daily_sma20)) == is_long
                htf_votes.append(1.0 if aligned else -1.0)
            if htf_votes:
                htf_mult = self._clamp(0.8 + 0.2 * (sum(htf_votes) / len(htf_votes)), 0.6, 1.0)
                mult *= htf_mult
                notes.append(f"htf{htf_mult:.2f}")
            return mult, notes

        # Volume expansion on the trigger is welcome (it confirms the
        # rejection); only extreme climax volume derisks, and less when
        # the trigger candle itself is strong.
        vol_mult = 1.0
        if vol_z > float(p["max_vol_z"]):
            excess = vol_z - float(p["max_vol_z"])
            vol_mult = self._clamp(1.0 / (1.0 + 0.30 * excess), 0.45, 1.0)

        reward_risk = float(p.get("reward_risk", 1.5))

        def _quality(is_long: bool, wick_ratio: float) -> tuple[float, float, list[str]]:
            """Pullback + trigger quality -> (size mult, confidence delta, notes)."""
            notes: list[str] = []
            # Depth: how far into/below the EMA20 zone the pullback dug.
            if is_long:
                depth_atr = (ema20 - min(low_px, prev_low)) / atr14 if atr14 > 0 else 0.0
            else:
                depth_atr = (max(high_px, prev_high) - ema20) / atr14 if atr14 > 0 else 0.0
            if depth_atr <= 0.5:
                depth_mult = 1.0
            elif depth_atr <= 1.0:
                depth_mult = 0.85
            else:
                depth_mult = self._clamp(1.0 / depth_atr, 0.5, 0.85)
            # Duration: bars spent on the wrong side of EMA20 recently.
            # A 2-6 bar digestion is healthy; a 1-bar tag or a >8 bar
            # slide is not.
            duration = 0
            if "ema20" in df.columns:
                recent = df.tail(12)
                wrong = (recent["close"] < recent["ema20"]) if is_long \
                    else (recent["close"] > recent["ema20"])
                duration = int(wrong.sum())
            if 2 <= duration <= 6:
                duration_mult = 1.0
            elif duration <= 1:
                duration_mult = 0.85
            else:
                duration_mult = self._clamp(1.0 - 0.05 * (duration - 6), 0.6, 0.95)
            # Volume contraction during the pullback vs the prior stretch.
            contraction_mult = 1.0
            if "volume" in df.columns and len(df) >= 20:
                recent_vol = float(df["volume"].tail(5).mean())
                prior_vol = float(df["volume"].iloc[-20:-5].mean())
                if prior_vol > 0 and math.isfinite(recent_vol) and math.isfinite(prior_vol):
                    ratio = recent_vol / prior_vol
                    if ratio <= 0.8:
                        contraction_mult = 1.0
                    elif ratio <= 1.2:
                        contraction_mult = 0.9
                    else:
                        contraction_mult = self._clamp(1.2 / ratio, 0.55, 0.9)
            pullback_mult = depth_mult * duration_mult * contraction_mult
            if pullback_mult < 0.99:
                notes.append(f"pullback{pullback_mult:.2f}")
            # Trigger quality scored into confidence: candle range in ATR
            # and where the close sits inside the range.
            range_atr = candle_range / atr14 if atr14 > 0 else 0.0
            close_loc = ((close_px - low_px) / candle_range) if is_long \
                else ((high_px - close_px) / candle_range)
            trigger_score = (0.5 * self._clamp(range_atr / 0.8, 0.0, 1.0)
                             + 0.5 * self._clamp(close_loc, 0.0, 1.0))
            conf_delta = 0.12 * (trigger_score - 0.5)
            # Strong trigger softens the climax-volume derisk.
            eff_vol_mult = vol_mult
            if vol_mult < 1.0 and trigger_score >= 0.7:
                eff_vol_mult = self._clamp(vol_mult + 0.5 * (1.0 - vol_mult), 0.45, 1.0)
            if eff_vol_mult < 0.99:
                notes.append(f"vol{eff_vol_mult:.2f}")
            return pullback_mult * eff_vol_mult, conf_delta, notes

        def _emit(is_long: bool, wick_ratio: float) -> Signal | None:
            # Emission dedup: the touch trigger re-fires every 1-min bar
            # while price oscillates around EMA20, and a selection/
            # conflict rejection does not consume the day gate, so the
            # same setup re-emitted bar after bar (Dec 11: 1,288 trend
            # signals, 1,164 selection-suppressed, each burning pipeline
            # + Gemini evaluation). Same symbol+direction within 10m is
            # the same setup, not new information. Not a ban: a fresh
            # pullback after the cooldown, or the opposite direction,
            # emits normally.
            _bar_ts = df.index[-1]
            _last_emit = self._last_emit.get((sym, is_long))
            if _last_emit is not None:
                try:
                    if (_bar_ts - _last_emit).total_seconds() < 10 * 60:
                        return None
                except TypeError:
                    pass
            # =============================================================================
            # [MODIFIED 2026-12-18]: Opt-in Counter-SPY VWAP Entry Guard
            # ORIGINAL INTENT: _direction_mult() only soft-derisked counter-SPY entries via
            # htf_mult (and levered-macro for ETFs) rather than blocking them.
            # REASON FOR CHANGE: 4-cohort audit showed counter-SPY trend_pullback entries
            # lost across Run 3 and Run 1 with zero drag on Run 4 or Dec 18; idiosyncratic
            # strength/weakness (rs >= 0.65 long / rs <= 0.35 short) bypasses the block.
            # SAFE ROLLBACK: Leave block_counter_spy_vwap=False (default).
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # # (no hard counter-SPY VWAP guard in _emit; only soft htf_mult derisk)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if p.get("block_counter_spy_vwap") is True:
                _spy_b = getattr(ctx, "spy_vwap_bias", None)
                _rs_tp = getattr(ctx, "rs_score", None)
                if is_long and _spy_b == "below" and not (_rs_tp is not None and _rs_tp >= 0.65):
                    return None
                if (not is_long) and _spy_b == "above" and not (_rs_tp is not None and _rs_tp <= 0.35):
                    return None
            # =============================================================================
            mult, notes = _direction_mult(is_long)
            q_mult, conf_delta, q_notes = _quality(is_long, wick_ratio)
            mult *= q_mult
            notes.extend(q_notes)
            # RSI outside the cooled band derisks by distance.
            lo_rsi, hi_rsi = (38.0, 65.0) if is_long else (35.0, 62.0)
            if rsi14 < lo_rsi or rsi14 > hi_rsi:
                dist = (lo_rsi - rsi14) if rsi14 < lo_rsi else (rsi14 - hi_rsi)
                mult *= self._clamp(1.0 - 0.02 * dist, 0.5, 0.95)
                notes.append("rsi-band")
            # Wick short of the rejection minimum derisks proportionally.
            min_wick = float(p["min_wick_ratio"])
            if wick_ratio < min_wick:
                mult *= self._clamp(0.55 + 0.45 * wick_ratio / max(min_wick, 1e-9), 0.55, 1.0)
                notes.append("weak-wick")
            # Pullback that dug through support/resistance derisks.
            buf = 0.75 * atr14  # support-breach reference (not the stop buffer)
            if is_long and low_px < ema50 - buf:
                mult *= 0.6
                notes.append("support-breach")
            if not is_long and high_px > ema50 + buf:
                mult *= 0.6
                notes.append("resistance-breach")
            # Entry-location stretch derisks; unverifiable VWAP fails closed.
            if vwap is None:
                return None
            is_sound, _ = _entry_location_assessment(
                symbol, close_px, vwap, atr14,
                OrderSide.BUY if is_long else OrderSide.SELL, max_stretch_atr=3.5)
            if not is_sound:
                mult *= 0.4
                notes.append("stretch")
            # Stop at the pullback swing extreme - 0.25 ATR, capped at
            # 1.25 ATR from entry. EMA50-0.75ATR routinely sat
            # 1.5-2.5 ATR away: full-R losses ~2.6x the decay-banked
            # wins. Swing invalidation is the thesis break point.
            # stop_atr_buffer / max_stop_atr params must reach the stop:
            # buffer was silently capped at 0.25 and the cap hardcoded
            # 1.25 ATR regardless of the (base-clamped) param.
            _swing_buf = float(p.get("stop_atr_buffer", 0.25)) * atr14
            _cap = float(p.get("max_stop_atr", 1.25)) * atr14
            _recent = df.tail(6)
            if is_long:
                swing = float(_recent["low"].min()) if "low" in _recent else low_px
                if not math.isfinite(swing):
                    swing = low_px
                stop = max(swing - _swing_buf, close_px - _cap)
            else:
                swing = float(_recent["high"].max()) if "high" in _recent else high_px
                if not math.isfinite(swing):
                    swing = high_px
                stop = min(swing + _swing_buf, close_px + _cap)
            risk = abs(close_px - stop)
            # Executable-risk floor: risk manager widens stops to
            # >=max(0.6 ATR, 0.45% price). A tight swing stop (0.2-0.3%)
            # was widened 2x while the 1.2R target stayed on raw risk,
            # so wins banked ~0.5R against full-R losses (Run4 avg win
            # $45 vs avg loss $116). Floor the stop itself so target,
            # trail and sizing all price the same R.
            risk = max(risk, 0.60 * atr14, 0.0045 * close_px)
            stop = close_px - risk if is_long else close_px + risk
            if risk <= 0 or not math.isfinite(risk):
                return None
            # Entry already extended >0.75 ATR beyond EMA20 is chasing,
            # not a pullback: steep derisk by extension.
            ext_atr = ((close_px - ema20) if is_long else (ema20 - close_px)) / atr14 if atr14 > 0 else 0.0
            if ext_atr > 0.75:
                mult *= self._clamp(0.75 / ext_atr, 0.30, 0.85)
                notes.append(f"ext-ema20 {ext_atr:.1f}atr")
            # Wide stop: inverse derisk (risk-normalized heat) not rejection.
            max_stop = float(p.get("max_stop_atr", 1.25)) * atr14
            if risk > max_stop:
                mult *= self._clamp(max_stop / risk, 0.3, 1.0)
                notes.append("wide-stop")
            mult = self._clamp(mult, 0.15, 1.0)
            # Confidence graded by the derisk mult: pipeline conflict and
            # risk quality read confidence, and trend's ungraded ~0.85
            # let weak pullbacks outrank cleaner momentum/bear setups
            # (and pass selection as "quality" the strategy itself had
            # already derisked to x0.15-0.4).
            confidence = self._clamp(
                (0.55 + 0.15 * min(2.0, er20) + 0.10 * min(1.0, wick_ratio)
                 + conf_delta) * (0.75 + 0.25 * mult),
                0.35, 0.90)
            # Trail tighter than full R so the runner locks progress sooner.
            trail = min(float(p.get("trail_risk_frac", 0.75)) * risk,
                        float(p.get("trail_atr_cap", 0.9)) * atr14)
            target = close_px + reward_risk * risk if is_long else close_px - reward_risk * risk
            self._last_emit[(sym, is_long)] = _bar_ts
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG if is_long else SignalAction.ENTER_SHORT,
                confidence=round(confidence, 4),
                strategy=self.name,
                reason=(f"Trend pullback {'long' if is_long else 'short'} "
                        f"(er20 {er20:.2f}, wick {wick_ratio:.2f}, size x{mult:.2f}"
                        + (f", {','.join(notes)}" if notes else "") + ")"),
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(trail, 4),
                dynamic_size_multiplier=round(mult, 4),
            )

        # Long Setup (uptrend pullback): touch + bullish rejection trigger
        # is the setup identity; quality gates derisk inside _emit.
        if is_uptrend:
            touched_ema = (low_px <= ema20 * 1.001) or (prev_low <= ema20 * 1.001)
            if touched_ema and close_px > open_px and close_px >= ema20:
                lower_wick = min(open_px, close_px) - low_px
                return _emit(True, lower_wick / candle_range)

        # Short Setup (downtrend pullback)
        elif is_downtrend:
            touched_ema = (high_px >= ema20 * 0.999) or (prev_high >= ema20 * 0.999)
            if touched_ema and close_px < open_px and close_px <= ema20:
                upper_wick = high_px - max(open_px, close_px)
                return _emit(False, upper_wick / candle_range)

        return None
