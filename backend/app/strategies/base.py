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

    # --- Self-describing strategy traits (read by the pipeline and engine) ---
    is_breakout: bool = False                   # True for breakout-style entries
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

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        self.params: dict = {**self.default_params, **(params or {})}
        self.enabled = enabled
        self._clamp_params()

    def _clamp_params(self) -> None:
        """Preset/DB params cannot widen the hard window or invert R:R."""
        for key in ("start_time",):
            if self.params.get(key):
                try:
                    t = dt_time.fromisoformat(str(self.params[key]))
                except ValueError:
                    t = self.hard_entry_start
                self.params[key] = max(t, self.hard_entry_start).isoformat(timespec="minutes")
        for key in ("end_time", "entry_cutoff_time"):
            if self.params.get(key):
                try:
                    t = dt_time.fromisoformat(str(self.params[key]))
                except ValueError:
                    t = self.hard_entry_end
                self.params[key] = min(t, self.hard_entry_end).isoformat(timespec="minutes")
        for key in ("reward_risk", "chop_reward_risk"):
            if self.params.get(key) is not None:
                try:
                    self.params[key] = max(float(self.params[key]), self.min_reward_risk)
                except (TypeError, ValueError):
                    self.params[key] = self.min_reward_risk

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
        """
        if approved:
            self.mark_traded(symbol, session_date)

    def mark_traded(self, symbol: str, session_date: object) -> None:
        """Record a symbol/day as consumed. Override in strategies that track it."""
        traded = getattr(self, "_traded", None)
        if isinstance(traded, set):
            traded.add((symbol, session_date))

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

        exit_at = ctx.last_trade_exit_at.get((self.name, symbol.upper()))
        if exit_at is not None and (ctx.now - exit_at).total_seconds() >= required_wait * 60.0:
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
    out: list[Strategy] = []
    for name, cls in REGISTRY.items():
        cfg = overrides.get(name, {})
        default_on = getattr(cls, "enabled_by_default", True)
        out.append(cls(params=cfg.get("params"), enabled=cfg.get("enabled", default_on)))
    return out
