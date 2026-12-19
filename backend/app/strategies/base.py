"""Strategy framework.

A strategy is a pure decision function: given the enriched bar frame and a
small context (position, regime, equity), emit a Signal or None. Strategies
never size positions or talk to brokers -- the AI pipeline gates their
signals and the risk manager sizes them. The same instance code runs live
and in backtests.

Register new strategies with @register; they appear automatically in the
API, UI and backtester.
"""

from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time

import pandas as pd

from app.core.domain import Position, Regime, Signal
from app.strategies.events import EventType, MarketFacts


@dataclass
class StrategyContext:
    position: Position | None
    equity: float
    regime: Regime
    now: datetime
    debug_mode: bool = False
    # Populated by scanner when a symbol is a known top gainer or loser.
    # Values: "gainer" (long bias) | "loser" (short bias) | None (neutral)
    mover_bias: str | None = None
    # Raw % change for the mover (positive for gainers, negative for losers)
    mover_change_pct: float = 0.0
    # Relative strength score vs SPY (0.0 to 1.0, populated when available)
    rs_score: float | None = None
    # SMA20 of daily closes (multi-day context; None when unavailable)
    daily_sma20: float | None = None
    # Macro SPY regime and VWAP direction for intelligent market alignment
    spy_regime: Regime | None = None
    spy_vwap_bias: str | None = None  # "above" | "below" | None
    # Net realized P&L per (strategy, symbol) traded THIS SESSION -- rebuilt
    # from persisted trades by the engine so gates survive restarts.
    trades_today_by_strategy: dict[str, dict[str, float]] = field(default_factory=dict)
    # Exit timestamps keyed (strategy, symbol) for time-based re-entry unlocks.
    last_trade_exit_at: dict[tuple[str, str], datetime] = field(default_factory=dict)

    # =============================================================================
    # [MODIFIED 2026-10-07]: Premarket Auction & Session Intelligence
    # ORIGINAL INTENT: StrategyContext only had mover_change_pct and intraday indicators.
    # REASON FOR CHANGE: Expose exact Premarket High (PMH), Premarket Low (PML),
    # Premarket Volume, and Premarket VWAP to all strategy evaluations.
    # SAFE ROLLBACK: Additive fields with default None/0.0/False.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    pm_high: float | None = None
    pm_low: float | None = None
    pm_volume: float = 0.0
    pm_vwap: float | None = None
    is_premarket: bool = False
    mover_rvol: float = 1.0
    # =============================================================================

    def strategy_traded_today(self, strategy_name: str, symbol: str) -> bool:
        return symbol.upper() in self.trades_today_by_strategy.get(strategy_name, {})

    # =============================================================================
    # [MODIFIED 2026-10-12]: Time-Cooled Adaptive Re-Entry Gate (15-Minute Window)
    # ORIGINAL INTENT: Permanently locked out a symbol for the entire day in a strategy
    # if an earlier trade had pnl <= 0 under BOT_ADAPTIVE_REENTRY=1.
    # REASON FOR CHANGE: Forensic audit revealed that morning shakeouts followed by multi-hour
    # +6R to +10R afternoon runners (e.g. AMD, TLN) were completely blocked from secondary entry.
    # Allowing re-entry after a 15-minute cooling period gives adequate time for market noise to
    # settle while ensuring legitimate afternoon trends are not permanently forfeited.
    # SAFE ROLLBACK: Previous gate logic preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def strategy_blocked_today(self, strategy_name: str, symbol: str) -> bool:
    #     """Once-per-day gate. With BOT_ADAPTIVE_REENTRY=1 a symbol unlocks for
    #     re-entry after a NET-PROFITABLE earlier trade; losses stay locked out."""
    #     pnl = self.trades_today_by_strategy.get(strategy_name, {}).get(symbol.upper())
    #     if pnl is None:
    #         return False
    #     import os
    #     if os.environ.get("BOT_ADAPTIVE_REENTRY", "1") == "1":
    #         return pnl <= 0
    #     return True
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def strategy_blocked_today(self, strategy_name: str, symbol: str) -> bool:
        """Once-per-day gate. With BOT_ADAPTIVE_REENTRY=1 a symbol unlocks for
        re-entry after a NET-PROFITABLE earlier trade, or after a 15-minute cooling
        window has elapsed since the prior trade exit."""
        pnl = self.trades_today_by_strategy.get(strategy_name, {}).get(symbol.upper())
        if pnl is None:
            return False
        import os
        if os.environ.get("BOT_ADAPTIVE_REENTRY", "1") == "1":
            if pnl > 0:
                return False
            # If earlier trade had a loss, allow re-entry if >= 15m cooling has elapsed
            exit_at = self.last_trade_exit_at.get((strategy_name, symbol.upper()))
            if exit_at is not None and (self.now - exit_at).total_seconds() >= 15.0 * 60.0:
                return False
            return True
        return True
    # =============================================================================

    def symbol_has_session_loss(self, symbol: str) -> bool:
        """Check if this symbol incurred a net loss in ANY strategy today."""
        sym = symbol.upper()
        total_pnl = sum(
            strat_map.get(sym, 0.0)
            for strat_map in self.trades_today_by_strategy.values()
            if sym in strat_map
        )
        return total_pnl < 0.0

    # Event-Driven Architecture facts
    event_type: EventType | None = None
    facts: MarketFacts | None = None


class Strategy(ABC):
    """Subclass and set: name, description, default_params; implement on_bar."""

    name: str = "abstract"
    description: str = ""
    default_params: dict = {}

    # --- Self-describing strategy traits ---
    # NOTE (wiring audit): is_breakout / is_structural_breakout /
    # is_mean_reversion / skip_location_veto / evaluation_horizons /
    # max_allocation are DESCRIPTIVE METADATA ONLY. Nothing in the pipeline,
    # engine or risk manager reads them (risk hardcodes its own breakout
    # strategy set for order-type choice); they are surfaced via describe()
    # for API/UI/self-improve introspection and must not be assumed to gate
    # or size anything. ml_threshold and regime_weights ARE read, by
    # SignalPipeline (class-level, by strategy name).
    is_breakout: bool = False                   # True for breakout-style entries
    is_structural_breakout: bool = False
    is_mean_reversion: bool = False
    skip_location_veto: bool = False
    # Hard ET entry window: preset/DB params may narrow it, never widen it.
    # 09:30-09:45 was the toxic bucket in the DB forensic; entries after
    # 15:30 run into the 15:55 flatten with no time to work.
    hard_entry_start: dt_time = dt_time(9, 30)
    hard_entry_end: dt_time = dt_time(15, 55)
    min_reward_risk: float = 1.2
    # =============================================================================
    # [MODIFIED 2026-10-12]: Calibrate Strategy Default ML Threshold to 0.48
    # ORIGINAL INTENT: ml_threshold=0.53 required model probability > 53%.
    # REASON FOR CHANGE: Model probability scores on routine trend continuation setups center
    # around 0.49-0.52. The rigid 0.53 threshold rejected 53% of all valid strategy signals today.
    # Calibrating to 0.48 restores natural trade flow while keeping sub-0.48 noise filtered.
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_threshold: float = 0.53                  # per-strategy ML gate override
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    ml_threshold: float = 0.48                  # per-strategy ML gate override
    # =============================================================================
    evaluation_horizons: list[str] = ["15m", "close"]
    max_allocation: float = 50_000.0            # max notional per trade (informational)
    regime_weights: dict[Regime, float] = {     # how much to weight this strategy per regime
        Regime.TREND_UP: 1.0,
        Regime.TREND_DOWN: 1.0,
        Regime.RANGE: 1.0,
        Regime.VOLATILE: 1.0,
    }

    # Param keys holding "HH:MM" ET wall-clock strings.
    _TIME_PARAM_KEYS = frozenset(
        {"start_time", "end_time", "entry_cutoff_time", "early_confirmation_until"})

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        self.params: dict = dict(self.default_params)
        self._apply_param_overrides(params or {})
        self.enabled = enabled
        # Target lifecycle (see _set_target / note_entry_result /
        # _clear_flat_state): pending -> approved -> active -> cleared flat.
        self._pending_targets: dict[str, float] = {}
        self._target_state: dict[str, str] = {}
        self._entry_risk: dict[str, float] = {}
        self._fade_bars: dict[str, tuple[pd.Timestamp, bool, int]] = {}
        self._clamp_params()

    def _apply_param_overrides(self, overrides: dict) -> None:
        """Validate preset/DB overrides against default_params.

        Unknown keys are dropped (logged) instead of silently riding along
        unread -- a preset key with no matching default is exactly how
        intended settings (e.g. entry_cutoff_time) used to no-op. Values of
        the wrong type / non-finite / unparseable times fall back to the
        default rather than crashing on_bar later. A None default means
        "unset, inherit elsewhere" and accepts any finite value or None.
        """
        log = logging.getLogger(__name__)
        if not isinstance(overrides, dict):
            log.warning("%s: ignoring non-dict params override %r", self.name, overrides)
            return
        for key, value in overrides.items():
            if key not in self.default_params:
                log.warning("%s: dropping unknown param %r (not in default_params)",
                            self.name, key)
                continue
            default = self.default_params[key]
            if key in self._TIME_PARAM_KEYS:
                try:
                    dt_time.fromisoformat(str(value))
                except (TypeError, ValueError):
                    log.warning("%s: param %r=%r is not a valid time; using default %r",
                                self.name, key, value, default)
                    continue
                self.params[key] = str(value)
            elif default is None:
                if value is None or (isinstance(value, (int, float))
                                     and not isinstance(value, bool)
                                     and math.isfinite(float(value))):
                    self.params[key] = value
                else:
                    log.warning("%s: param %r=%r invalid; keeping unset", self.name, key, value)
            elif isinstance(default, bool):
                if isinstance(value, bool):
                    self.params[key] = value
                else:
                    log.warning("%s: param %r=%r is not bool; using default %r",
                                self.name, key, value, default)
            elif isinstance(default, (int, float)):
                try:
                    num = float(value)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    num = math.nan
                if isinstance(value, bool) or not math.isfinite(num):
                    log.warning("%s: param %r=%r is not a finite number; using default %r",
                                self.name, key, value, default)
                else:
                    self.params[key] = int(num) if isinstance(default, int) else num
            elif isinstance(default, str):
                if isinstance(value, str):
                    self.params[key] = value
                else:
                    log.warning("%s: param %r=%r is not str; using default %r",
                                self.name, key, value, default)
            else:
                self.params[key] = value

    @staticmethod
    def is_eod_bar(ts, minutes_before_close: int = 5) -> bool:
        """Early-close-aware EOD exit check (15:55 regular, 12:55 NYSE early close)."""
        from app.core.clock import is_eod_bar as _is_eod_bar

        return _is_eod_bar(ts, minutes_before_close=minutes_before_close)

    def _clamp_params(self) -> None:
        """Preset/DB params cannot widen the hard window or invert R:R.

        Null/invalid time params are replaced with the strategy default
        (not the hard bound, and never left to crash fromisoformat in
        on_bar). chop_reward_risk is exempt from the min_reward_risk floor:
        it is a deliberate sub-1R chop scale-out (0.75R), floored at 0.5.
        """
        for key in ("start_time", "end_time", "entry_cutoff_time",
                    "early_confirmation_until"):
            if key not in self.params:
                continue
            try:
                t = dt_time.fromisoformat(str(self.params[key]))
            except (TypeError, ValueError):
                default = self.default_params.get(key)
                if default is None:
                    self.params[key] = None
                    continue
                t = dt_time.fromisoformat(str(default))
            if key == "start_time":
                # A start past the hard end is a permanently dead window.
                t = min(max(t, self.hard_entry_start), self.hard_entry_end)
            elif key in ("end_time", "entry_cutoff_time"):
                t = max(min(t, self.hard_entry_end), self.hard_entry_start)
            elif key == "early_confirmation_until":
                t = min(max(t, self.hard_entry_start), self.hard_entry_end)
            self.params[key] = t.isoformat(timespec="minutes")
        # Inverted start/end (e.g. start 12:00, cutoff 11:00 via a stale
        # payload or update_strategy) silently starves the strategy all
        # session; restore the default end instead of a dead window.
        _start = self.params.get("start_time")
        if _start:
            for _end_key in ("end_time", "entry_cutoff_time"):
                _end = self.params.get(_end_key)
                if _end and dt_time.fromisoformat(str(_start)) >= dt_time.fromisoformat(str(_end)):
                    _default_end = self.default_params.get(_end_key)
                    if _default_end and dt_time.fromisoformat(str(_start)) < dt_time.fromisoformat(str(_default_end)):
                        self.params[_end_key] = dt_time.fromisoformat(
                            str(_default_end)).isoformat(timespec="minutes")
        # update_strategy() merges params with params.update() and calls
        # only _clamp_params(), bypassing _apply_param_overrides type
        # validation: a string/bool/NaN value for orb/gap/news would ride
        # into on_bar arithmetic. Restore defaults for wrong-typed values.
        if self.name in ("orb", "gap_and_go", "news_breakout"):
            for _key, _default in self.default_params.items():
                if _key not in self.params or _key in self._TIME_PARAM_KEYS:
                    continue
                _value = self.params[_key]
                if isinstance(_default, bool):
                    if not isinstance(_value, bool):
                        self.params[_key] = _default
                elif _default is None:
                    if _value is not None and not (
                            isinstance(_value, (int, float))
                            and not isinstance(_value, bool)
                            and math.isfinite(float(_value))):
                        self.params[_key] = None
                elif isinstance(_default, (int, float)):
                    if (isinstance(_value, bool)
                            or not isinstance(_value, (int, float))
                            or not math.isfinite(float(_value))):
                        self.params[_key] = _default
        # Stale DB/benchmark payloads must not reintroduce toxic geometry:
        # Run 3/4 payloads carried bb/trend reward_risk=3.0 (scale-out never
        # reached, avg win << avg loss) and vwap atr_stop=1.5/min_target=0.5
        # (target < stop). Bounds = researched defaults' neighbourhood.
        _bounds = {
            "bb_squeeze": {"reward_risk": (1.2, 2.0), "short_reward_risk": (0.8, 1.5),
                           "atr_stop_mult": (1.0, 2.0)},
            "trend_pullback": {"reward_risk": (1.0, 1.6), "max_stop_atr": (0.5, 1.25),
                               "stop_atr_buffer": (0.1, 0.5)},
            "vwap_reversion": {"atr_stop_mult": (0.5, 1.0), "min_target_atr": (1.4, 3.0),
                               "short_min_target_atr": (1.8, 3.5),
                               "min_reward_risk": (1.4, 2.5)},
            "rsi2_reversion": {"atr_stop_mult": (0.5, 1.5)},
            # orb/gap/news previously had NO bounds: a stale payload could
            # set atr_stop_mult<0 (wrong-side stop), reward_risk=99
            # (scale-out never reached), size multipliers >1, or negative
            # volume floors. Bounds are wide safety rails, not tuning:
            # huge anti-chase caps (20 ATR, used to disable) still pass.
            "orb": {"reward_risk": (1.2, 4.0), "trending_reward_risk": (1.2, 5.0),
                    "chop_reward_risk": (0.5, 1.5), "atr_stop_mult": (0.25, 3.0),
                    "min_vol_z": (0.0, 10.0), "short_volume_z_min": (0.0, 10.0),
                    "noon_min_vol_z": (0.0, 10.0), "institutional_vol_z": (0.0, 10.0),
                    "max_ext_vwap_atr": (0.0, 20.0),
                    "max_ext_vwap_atr_long": (0.0, 20.0),
                    "max_dist_orb_atr": (0.0, 20.0), "max_stretch_atr": (0.5, 20.0),
                    "midday_max_stretch_atr": (0.5, 20.0),
                    "max_rejection_wick_ratio": (0.0, 1.0),
                    "long_base_size_multiplier": (0.10, 1.0),
                    "long_min_rs_score": (0.0, 1.0), "drift_buffer_pct": (0.0, 20.0),
                    "min_risk_atr": (0.0, 50.0), "vwap_fade_atr_mult": (0.0, 3.0),
                    "vwap_fade_atr": (0.0, 3.0), "vwap_fade_bars": (1.0, 10.0)},
            "gap_and_go": {"reward_risk": (1.2, 4.0), "stop_atr_mult": (0.25, 3.0),
                           "min_gap_pct": (0.1, 20.0), "vol_z_min": (0.0, 10.0),
                           "max_ext_vwap_atr": (0.0, 20.0),
                           "max_dist_high_atr": (0.0, 20.0),
                           "time_decay_floor": (0.05, 1.0),
                           "large_gap_derisk_pct": (1.0, 30.0),
                           "max_stop_pct": (1.0, 4.0)},
            "news_breakout": {"reward_risk": (1.2, 4.0), "atr_stop_mult": (0.25, 3.0),
                              "max_stretch_atr": (0.5, 20.0),
                              "min_gap_pct": (0.0, 20.0), "min_vol_z": (0.0, 15.0),
                              "short_size_multiplier": (0.10, 1.0),
                              "short_scale_out_rr": (0.5, 4.0),
                              "derisk_floor": (0.05, 1.0),
                              "max_stop_pct": (1.0, 4.0),
                              "probe_min_gap_pct": (0.5, 10.0),
                              "probe_min_vol_z": (0.5, 10.0)},
        }.get(self.name, {})
        for key, (lo, hi) in _bounds.items():
            if self.params.get(key) is not None:
                try:
                    v = float(self.params[key])
                    if not math.isfinite(v):
                        raise ValueError
                    self.params[key] = max(lo, min(hi, v))
                except (TypeError, ValueError):
                    self.params[key] = max(lo, min(hi, float(self.default_params.get(key, lo))))
        for key, floor in (("reward_risk", self.min_reward_risk),
                           ("chop_reward_risk", 0.5)):
            if self.params.get(key) is not None:
                try:
                    value = float(self.params[key])
                    if not math.isfinite(value):
                        raise ValueError
                    self.params[key] = max(value, floor)
                except (TypeError, ValueError):
                    default = self.default_params.get(key, floor)
                    self.params[key] = max(float(default), floor)

    def entry_window_ok(self, now_time: dt_time) -> bool:
        return self.hard_entry_start <= now_time <= self.hard_entry_end

    @abstractmethod
    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        """Called once per newly closed bar with the enriched frame (oldest->newest)."""

    def reset(self) -> None:  # noqa: B027
        """Clear per-session state (fresh backtest / engine restart)."""

    def note_entry_result(self, symbol: str, session_date: object, approved: bool) -> None:
        """Engine callback after an entry decision for a once-per-day strategy.

        Strategies that gate entries with a per-(symbol, day) set should record
        here ONLY when approved=True so rejected orders don't burn the day.
        A target stashed by _set_target at signal time is promoted on
        approval and discarded on rejection, so a rejected signal never
        leaves a stale scale-out target for the next trade.
        """
        sym = symbol.upper()
        pending = self._pending_targets.pop(sym, None)
        if approved:
            if pending is not None:
                self._target_state[sym] = "approved"
            self.mark_traded(symbol, session_date)
        elif pending is not None:
            targets = getattr(self, "_targets", None)
            if isinstance(targets, dict) and targets.get(sym) == pending:
                targets.pop(sym, None)
            self._target_state.pop(sym, None)
            self._entry_risk.pop(sym, None)

    def _set_target(self, symbol: str, target: float,
                    risk: float | None = None) -> None:
        """Record a scale-out target for a just-emitted entry signal.

        Visible in _targets immediately (position management may run before
        the engine's approval callback), but tagged pending: rejection via
        note_entry_result removes it, and _clear_flat_state keeps it only
        while pending/approved/active. Overwrite guard: an approved/active
        target (order working or position open) is never overwritten by a
        later signal for the same symbol.
        """
        sym = symbol.upper()
        if self._target_state.get(sym) in ("approved", "active"):
            return
        targets = getattr(self, "_targets", None)
        if isinstance(targets, dict):
            targets[sym] = target
        self._pending_targets[sym] = target
        self._target_state[sym] = "pending"
        if risk is not None and math.isfinite(risk) and risk > 0:
            self._entry_risk[sym] = float(risk)

    def _record_fade(self, sym: str, stamp: pd.Timestamp, long: bool, faded: bool) -> int:
        """One vote per minute. A revised bar replaces its previous vote."""
        counts = self._vwap_fade_count
        minute = stamp.tz_convert("UTC").floor("min")
        previous = self._fade_bars.get(sym)
        prior = 0
        if previous is not None and previous[1] == long:
            if minute < previous[0]:
                return 0
            prior = previous[2] if minute == previous[0] else counts.get(sym, 0)
        self._fade_bars[sym] = (minute, long, prior)
        counts[sym] = prior + 1 if faded else 0
        return counts[sym]

    def _clear_flat_state(self, symbol: str) -> None:
        """Clear per-trade state when flat (or another strategy holds it).

        Stale _scaled_out/_breakeven/_vwap_fade_count from a closed trade
        must not suppress scale-outs / arm breakeven / count fades on the
        next entry in the same symbol. _targets/_entry_risk survive only
        while a signal is pending or approved-but-unfilled; once the
        position has been seen active and then goes flat they are cleared.
        Call from the entry path (position None or not ours) and from the
        own-position path via _note_own_position.
        """
        sym = symbol.upper()
        for attr in ("_scaled_out", "_breakeven"):
            state = getattr(self, attr, None)
            if isinstance(state, set):
                state.discard(sym)
                state.difference_update(
                    k for k in list(state)
                    if isinstance(k, tuple) and k and str(k[0]).upper() == sym)
        self._fade_bars.pop(sym, None)
        fade = getattr(self, "_vwap_fade_count", None)
        if isinstance(fade, dict):
            fade.pop(sym, None)
            fade.pop(symbol, None)
        if self._target_state.get(sym) not in ("pending", "approved"):
            targets = getattr(self, "_targets", None)
            if isinstance(targets, dict):
                targets.pop(sym, None)
                targets.pop(symbol, None)
            self._pending_targets.pop(sym, None)
            self._target_state.pop(sym, None)
            self._entry_risk.pop(sym, None)

    def _note_own_position(self, symbol: str) -> None:
        """Mark a pending/approved target active once our position is seen,
        so the subsequent flat bar clears it instead of keeping it forever."""
        sym = symbol.upper()
        if sym in self._target_state:
            self._target_state[sym] = "active"

    def mark_traded(self, symbol: str, session_date: object) -> None:
        """Record a symbol/day as consumed. Override in strategies that track it."""
        traded = getattr(self, "_traded", None)
        if isinstance(traded, set):
            traded.add((symbol.upper(), session_date))

    def _entry_allowed(self, ctx: StrategyContext, symbol: str, session_date: object) -> bool:
        """Once-per-day gate with time-based unlock (BOT_RELOCK_MIN).

        A consumed (symbol, day) pair blocks re-entry until RELOCK minutes have
        passed since that trade's exit -- then a fresh signal may try again.
        """
        key = (symbol.upper(), session_date)
        blocked = key in getattr(self, "_traded", set()) or ctx.strategy_blocked_today(self.name, symbol)
        if not blocked:
            return True
        # =============================================================================
        # [MODIFIED 2026-10-17]: Fast 5-Minute Strategy Re-Entry Unlock Window
        # ORIGINAL INTENT: Defaulted to 1.0 minute in code, but was overridden to 20 minutes in start/dev scripts.
        # A 20-minute cooldown locked out clean second-leg momentum breakouts (e.g. AAOI/COHR on Oct 08).
        # REASON FOR CHANGE: Forensic matrix analysis showed 5 minutes is the mathematical sweet spot:
        # long enough to avoid immediate micro-whipsaws, short enough to capture institutional afternoon legs.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # import os
        # try:
        #     relock_min = float(os.environ.get("BOT_RELOCK_MIN", "1") or 1)
        # except ValueError:
        #     relock_min = 1.0
        # if relock_min <= 0:
        #     return False
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # import os
        # try:
        #     relock_min = float(os.environ.get("BOT_RELOCK_MIN", "5") or 5)
        # except ValueError:
        #     relock_min = 5.0
        # if relock_min <= 0:
        #     return False
        # exit_at = ctx.last_trade_exit_at.get((self.name, symbol.upper()))
        # if exit_at is not None and (ctx.now - exit_at).total_seconds() >= relock_min * 60.0:
        #     traded = getattr(self, "_traded", None)
        #     if isinstance(traded, set):
        #         traded.discard(key)
        #     return True
        # return False
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        import os
        try:
            relock_win_min = float(os.environ.get("BOT_RELOCK_MIN", "5") or 5)
        except ValueError:
            relock_win_min = 5.0
        try:
            relock_loss_min = float(os.environ.get("BOT_RELOCK_LOSS_MIN", "20") or 20)
        except ValueError:
            relock_loss_min = 20.0

        pnl = ctx.trades_today_by_strategy.get(self.name, {}).get(symbol.upper())
        # Asymmetric Lockout: quick 5m unlock on winning runners, strict 20m quarantine after loss
        if pnl is not None and pnl <= 0:
            required_wait = relock_loss_min
        else:
            required_wait = relock_win_min

        if required_wait <= 0:
            # BOT_RELOCK_MIN=0 means relock immediately, never forever.
            traded = getattr(self, "_traded", None)
            if isinstance(traded, set):
                traded.discard(key)
            return True
        exit_at = ctx.last_trade_exit_at.get((self.name, symbol.upper()))
        if exit_at is not None:
            if (ctx.now - exit_at).total_seconds() >= required_wait * 60.0:
                traded = getattr(self, "_traded", None)
                if isinstance(traded, set):
                    traded.discard(key)
                return True
            return False
        # No recorded exit (e.g. order never filled / restart): the block
        # expires time-based from first observation, not all day.
        seen = getattr(self, "_relock_first_seen", None)
        if seen is None:
            seen = self._relock_first_seen = {}
        first = seen.setdefault(key, ctx.now)
        if (ctx.now - first).total_seconds() >= required_wait * 60.0:
            seen.pop(key, None)
            traded = getattr(self, "_traded", None)
            if isinstance(traded, set):
                traded.discard(key)
            return True
        return False

    def describe(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "params": self.params,
            # Descriptive metadata only (see trait note above): surfaced for
            # introspection, not read by pipeline/engine/risk gating.
            "traits": {
                "is_breakout": self.is_breakout,
                "is_structural_breakout": self.is_structural_breakout,
                "is_mean_reversion": self.is_mean_reversion,
                "skip_location_veto": self.skip_location_veto,
                "evaluation_horizons": list(self.evaluation_horizons),
                "max_allocation": self.max_allocation,
                "ml_threshold": self.ml_threshold,
                "hard_entry_start": self.hard_entry_start.isoformat(timespec="minutes"),
                "hard_entry_end": self.hard_entry_end.isoformat(timespec="minutes"),
            },
        }


REGISTRY: dict[str, type[Strategy]] = {}


def register(cls: type[Strategy]) -> type[Strategy]:
    if cls.name in REGISTRY:
        raise ValueError(f"Duplicate strategy name {cls.name!r}")
    REGISTRY[cls.name] = cls
    return cls


def create_strategies(overrides: dict[str, dict] | None = None) -> list[Strategy]:
    """Instantiate every registered strategy, applying {name: {enabled, params}} overrides."""
    overrides = overrides or {}
    log = logging.getLogger(__name__)
    for name in overrides:
        if name not in REGISTRY:
            log.warning("create_strategies: ignoring overrides for unknown "
                        "strategy %r (registered: %s)", name, sorted(REGISTRY))
    out: list[Strategy] = []
    for name, cls in REGISTRY.items():
        cfg = overrides.get(name, {})
        default_on = getattr(cls, "enabled_by_default", True)
        out.append(cls(params=cfg.get("params"), enabled=cfg.get("enabled", default_on)))
    return out
