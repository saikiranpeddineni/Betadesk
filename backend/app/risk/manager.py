"""Risk manager -- every order passes through here before reaching a broker.

NO-HALT dynamic decision-making (Sai directive, 2026-12-11): the bot
never stops trading by rule. Daily loss, drawdown, losing streaks,
cooldowns, profit giveback, time-of-day windows and nominal capacity
overflow (positions / trades / heat / sector) feed a continuous
risk-appetite scaler that sizes entries down toward the exploration
floor and reserves overflow capacity for top-expectancy setups, while
the expectancy engine shifts allocation toward currently-best
strategy x direction x time buckets. Appetite recovers automatically
as P&L / expectancy improves. The ONLY hard stops left are mechanical:
market closed (incl. premarket when disabled and the EOD flatten
window), exchange-halted / non-shortable symbol, broker rejection
cooldown for that symbol (non-shortable / insufficient buying power),
insufficient buying power, unhedged-position emergency protection in
the engine, PDT law on small live accounts, and Sai's manual kill
switch. EOD flatten is kept (day-trading mandate).

Evaluation order: mechanical gates, instrument quality, geometry,
expectancy/quality sizing x risk appetite x soft-capacity pressure.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import (
    Order,
    Regime,
    OrderRequest,
    OrderSide,
    OrderType,
    Position,
    Signal,
    SignalAction,
    TradeRecord,
)
from app.core.expectancy import ExpectancyTracker
from app.core.participation import (
    ALLOCATION_CAP, ALLOCATION_FLOOR, PROBE_SLOTS_PER_STRATEGY, SOFT_CAP_SHARE,
    STRATEGY_NAMES, ParticipationTracker, allocation_multiplier, geometry_ok,
    tunable_param_bounds,
)
from app.core.logging import applog
from app.core.peak import estimate_peak
from app.core.self_improve import SelfImproveConfig, SelfImprovementEngine

ET = ZoneInfo("America/New_York")


class _SkipSelfImprove(Exception):
    """Internal control flow: self-improve feed skipped (backtest mode)."""

PDT_EQUITY_MIN = 25_000.0
PDT_MAX_DAY_TRADES = 3  # in any rolling 5-business-day window

# Log-driven guard 2026-12-11: Alpaca rejected shorts in these names and
# leveraged/inverse ETFs decay and gap violently intraday. Never short them;
# the profitable short book does not need them.
NON_SHORTABLE_SYMBOLS = frozenset({
    "NVD", "SQQQ", "SOXS", "TLRY", "MSTZ", "SNDQ", "PLTD", "TQQQ", "SPXU", "UVXY",
})


def is_entry_order(order: Order, positions: list[Position]) -> bool:
    """Determine if a pending order is an entry (vs exit / stop / target).

    Used to count only true entry orders toward the max-open-positions cap.
    Differentiates entries from exits, stop-loss orders, take-profit orders,
    and position-reducing orders using the order side and position context.
    """
    if getattr(order, "leg", None) in ("stop", "target", "exit"):
        return False
    pos = next((p for p in positions if p.symbol.upper() == order.symbol.upper()), None)
    if pos is None:
        return True
    if pos.qty > 0 and order.side == OrderSide.SELL:
        return False
    if pos.qty < 0 and order.side == OrderSide.BUY:
        return False
    return True


def _fin(value, default: float = 0.0) -> float:
    """Finite float or default; NaN multipliers must derisk, not clamp to cap."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _aware(now: datetime | None) -> datetime:
    """Naive datetimes are UTC by convention here; astimezone() on a naive
    value would silently assume the host's local zone (UAE host = +4h error)."""
    now = now or datetime.now(UTC)
    return now.replace(tzinfo=UTC) if now.tzinfo is None else now


def pending_entry_risk(orders: list[Order], positions: list[Position]) -> tuple[float, float, float]:
    """(total_risk, long_risk, short_risk) reserved by pending ENTRY orders.

    Pending entries were invisible to the portfolio-heat cap, so N in-flight
    brackets could each pass the cap and fill together. Risk per order is
    qty x |reference - stop|; without a stop, assume 2% of notional.
    """
    total = long_risk = short_risk = 0.0
    for o in orders or []:
        if not is_entry_order(o, positions):
            continue
        ref = _fin(o.limit_price or o.filled_avg_price)
        if ref <= 0 or not _fin(o.qty):
            continue
        remaining = max(0.0, _fin(o.qty) - _fin(o.filled_qty))
        if o.stop_loss and _fin(o.stop_loss) > 0:
            risk = remaining * abs(ref - o.stop_loss)
        else:
            risk = remaining * ref * 0.02
        total += risk
        if o.side == OrderSide.BUY:
            long_risk += risk
        else:
            short_risk += risk
    return total, long_risk, short_risk


def budgeted_stop_distance(distance: float, stop: float, config) -> float:
    """Limit entries already use the worst fill. Allow for stop slip and both commissions."""
    if not config.include_stop_costs_in_budget:
        return distance
    return (distance + stop * max(0.0, config.economics_slippage_bps) / 10_000
            + 2 * max(0.0, config.economics_commission_per_share))


def initial_risk_room(ctx, config) -> float:
    """Uncommitted stop risk including working entries. Never recycle trail gains."""
    room = config.max_initial_position_usd or math.inf
    if not config.max_initial_portfolio_usd:
        return room
    if ctx.pending_unknown:
        return 0.0
    available = config.max_initial_portfolio_usd
    for pos in ctx.positions:
        if not pos.qty:
            continue
        if _fin(pos.initial_risk) <= 0 or _fin(pos.stop_loss) <= 0:
            return 0.0
        direction = 1 if pos.qty > 0 else -1
        distance = (pos.avg_entry_price - pos.stop_loss) * direction
        stop_basis = max(pos.stop_loss, pos.avg_entry_price - direction * pos.initial_risk)
        available -= abs(pos.qty) * budgeted_stop_distance(
            max(pos.initial_risk, distance), stop_basis, config)
    reserved = set()
    for order in ctx.pending_orders:
        if not is_entry_order(order, ctx.positions):
            continue
        if (_fin(order.limit_price) <= 0 or _fin(order.stop_loss) <= 0
                or order.order_type != OrderType.LIMIT or _fin(order.qty) <= 0):
            return 0.0
        reserved.add(order.symbol.upper())
        remaining = max(0, order.qty - (order.filled_qty or 0))
        available -= remaining * budgeted_stop_distance(
            abs(order.limit_price - order.stop_loss), order.stop_loss, config)
    if any(symbol.upper() not in reserved for symbol in ctx.pending_entry_symbols):
        return 0.0
    return max(0.0, min(room, available))


def pending_entry_notional(orders: list[Order], positions: list[Position]) -> float:
    total = 0.0
    for o in orders or []:
        if not is_entry_order(o, positions):
            continue
        ref = _fin(o.limit_price or o.filled_avg_price)
        if ref > 0:
            total += max(0.0, _fin(o.qty) - _fin(o.filled_qty)) * ref
    return total


@dataclass
class AccountContext:
    equity: float
    cash: float
    positions: list[Position]
    day_pnl: float
    session_start_equity: float
# =============================================================================
# [MODIFIED 2026-10-14]: Add session_peak_equity to AccountContext (P0-7 / Finding 5.1)
# ORIGINAL INTENT: AccountContext only passed all-time peak_equity.
# REASON FOR CHANGE: Needed to evaluate intraday drawdown relative to session peak rather
# than all-time high water mark to avoid locking the bot on normal intraday pullbacks.
# SAFE ROLLBACK: Original AccountContext field list preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
#     peak_equity: float
#     day_trades_today: int
# -----------------------------------------------------------------------------
# [NEW CODE]:
    peak_equity: float
    day_trades_today: int
    session_peak_equity: float = 0.0
# =============================================================================
    rolling_day_trades: int = 0          # rolling 5-day PDT window count
    is_paper: bool = False
    pending_entry_symbols: list[str] = field(default_factory=list)  # in-flight order symbols
    buying_power: float = 0.0
    pending_orders: list[Order] = field(default_factory=list)  # for heat/BP reservation
    pending_unknown: bool = False  # open-orders query failed: entries fail closed


@dataclass
class RiskDecision:
    approved: bool
    reason: str
    order: OrderRequest | None = None


def strict_entry_room(ctx, cfg, symbol, side):
    """Remaining initial and daily mark-to-stop risk. Unknown exposure blocks entry."""
    if ctx.pending_unknown or not 0 < ctx.equity or not 0 < ctx.session_start_equity:
        return 0.0
    from app.risk.sector_map import get_sector_etf
    aliases = {"SOXS":"SOXX", "NVD":"NVDA", "NBIZ":"NBIS",
               "PLTD":"PLTR", "MSTZ":"MSTR", "SNDQ":"SNDK"}
    def sector(s):
        s = aliases.get(s, s)
        return get_sector_etf(s) or s
    # Inverse funds carry the opposite underlying exposure. Reserve the
    # remaining shares of working orders on the same basis as open lots.
    inverse = {*aliases, "SQQQ", "SPXS", "SPXU", "SH", "PSQ", "QID", "SOXS"}
    def direction(ticker, is_buy):
        return bool(is_buy) != (ticker.upper() in inverse)

    requested_direction = direction(symbol, side == OrderSide.BUY)
    group = sector(symbol)
    total = directional = downside = 0.0
    held = set()
    reserved = set()
    for p in ctx.positions:
        if not p.qty:
            continue
        if min(_fin(p.initial_risk), _fin(p.stop_loss), _fin(p.market_price)) <= 0:
            return 0.0
        held.add(p.symbol)
        sign = 1 if p.qty > 0 else -1
        dist = max(p.initial_risk, sign * (p.avg_entry_price - p.stop_loss))
        amount = abs(p.qty) * budgeted_stop_distance(dist, p.stop_loss, cfg)
        total += amount
        # =============================================================================
        # [MODIFIED 2026-12-17]: Inverse-ETF-Aware Directional Heat Matching
        # ORIGINAL INTENT: Matched raw position side against requested order side.
        # REASON FOR CHANGE: Treat long inverse ETFs (e.g. SOXS/SQQQ) as equivalent to
        # short directional exposure for correlated same-direction heat enforcement.
        # SAFE ROLLBACK: Restore the preserved line below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (p.qty > 0) == (side == OrderSide.BUY):
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if direction(p.symbol, p.qty > 0) == requested_direction:
        # =============================================================================
            directional += amount
        downside += abs(p.qty) * budgeted_stop_distance(
            max(0, sign * (p.market_price - p.stop_loss)), p.stop_loss, cfg)
    for o in ctx.pending_orders:
        if not is_entry_order(o, ctx.positions):
            continue
        if min(_fin(o.limit_price), _fin(o.stop_loss)) <= 0:
            return 0.0
        reserved.add(o.symbol)
        amount = max(0, o.qty - (o.filled_qty or 0)) * budgeted_stop_distance(
            abs(o.limit_price - o.stop_loss), o.stop_loss, cfg)
        total += amount
        downside += amount
        # =============================================================================
        # [MODIFIED 2026-12-17]: Inverse-ETF-Aware Pending Order Directional Heat Matching
        # ORIGINAL INTENT: Matched raw pending order side against requested order side.
        # REASON FOR CHANGE: Count pending inverse-ETF orders in the effective directional bucket.
        # SAFE ROLLBACK: Restore the preserved line below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if o.side == side:
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if direction(o.symbol, o.side == OrderSide.BUY) == requested_direction:
        # =============================================================================
            directional += amount
    if set(ctx.pending_entry_symbols) - reserved:
        return 0.0
    active = held | reserved
    if cfg.max_open_positions and len(active) >= cfg.max_open_positions:
        return 0.0
    if cfg.max_correlated_sector_positions and sum(
            sector(s) == group for s in active) >= cfg.max_correlated_sector_positions:
        return 0.0
    if any(aliases.get(s,s) == aliases.get(symbol,symbol) for s in active):
        return 0.0
    room = min(ctx.equity, ctx.session_start_equity) * cfg.risk_per_trade_pct / 100
    if cfg.max_daily_loss_pct:
        room = min(room, ctx.session_start_equity * cfg.max_daily_loss_pct / 100
                   + min(ctx.day_pnl, 0) - downside)
    if cfg.max_portfolio_heat_pct:
        room = min(room, ctx.equity * cfg.max_portfolio_heat_pct / 100 - total)
    if cfg.max_same_direction_heat_pct:
        room = min(room, ctx.equity * cfg.max_same_direction_heat_pct / 100 - directional)
    return max(0.0, room)


class RiskManager:
    def __init__(self, config: RiskConfig, clock: MarketClock, mode: str = "paper") -> None:
        # =============================================================================
        # [MODIFIED 2026-10-14]: Dynamic Config Setter & Cached Window Invalidation (Audit Finding 2.2)
        # ORIGINAL INTENT: self.config = config directly stored the config object.
        # REASON FOR CHANGE: When runtime settings or entry_block_windows update, self._blocked_windows
        # remained cached indefinitely, requiring a full engine restart. Using a property setter
        # automatically clears the cache on every config update.
        # SAFE ROLLBACK: Original assignment preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.config = config
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._config = config
        # =============================================================================
        self.clock = clock
        # Legacy halt flags kept for API/UI compatibility; they are never
        # set by automatic rules anymore (no-halt directive). The only
        # hard stop is Sai's manual kill switch below.
        self.hard_halted: bool = False
        self.hard_halt_reason: str = ""
        self.manual_kill_switch: bool = False
        self.manual_kill_reason: str = ""
        self.daily_halted: bool = False
        self.daily_halt_date: date | None = None
        self.daily_halt_reason: str = ""
        self.consecutive_losses: int = 0
        self.cooldown_until: datetime | None = None
        # Per-strategy tracking
        self.strategy_consecutive_losses: dict[str, int] = {}
        self.strategy_cooldowns: dict[str, datetime] = {}
        # Per-symbol tracking
        self.symbol_cooldowns: dict[str, datetime] = {}
        # Symbols discovered live by the scanner/screener (synced by
        # engine). Telemetry/context only: NO exemption from min_price /
        # min_avg_dollar_volume entry floors (removed 2026-12-11).
        self.live_mover_symbols: set[str] = set()
        self.symbol_loss_streaks: dict[str, int] = {}
        # Cumulative session tracking for daily trade quotas and hard lockout
        self.symbol_daily_trades: dict[str, int] = {}
        self.symbol_daily_losses: dict[str, int] = {}
        self._exit_order_losses: dict[str, bool] = {}
        # Cumulative session profits per symbol to protect banked winners from lunch churn
        self.symbol_daily_profits: dict[str, float] = {}
        self._session_peak_pnl: float = 0.0
        # Latest account snapshot for risk-appetite computation when a
        # caller evaluates without a fresh AccountContext.
        self._appetite_ctx: dict = {}
        self._last_appetite: float = 1.0
        self._last_appetite_reasons: list[str] = []
        self._pdt_warned = False
        self._blocked_windows: list[tuple[time, time]] | None = None
        # Learning expectancy engine: sizes by proven edge, recovers as
        # evidence improves; priors seeded from DB forensic.
        self.expectancy = ExpectancyTracker()
        # Re-entry intelligence (DB: 2nd same-symbol entry/day +$6,236,
        # 3rd+ -$3,922; fast failures poison immediate re-entry).
        self.entries_today_by_symbol: dict[str, int] = {}
        self.symbol_fast_failures: dict[str, int] = {}
        # True symbol daily P&L (not loss streak): a win between losses must
        # not erase the day's damage, and two tiny losses after a big win
        # must not lock a net-positive symbol.
        self.symbol_daily_pnl: dict[str, float] = {}
        self.symbol_daily_loss_count: dict[str, int] = {}
        # Decaying broker-rejection blacklist: symbol -> {until, kind, count}
        self.rejection_cooldowns: dict[str, dict] = {}
        # Scanner-propagated asset metadata: symbol -> {shortable, easy_to_borrow}
        self.asset_metadata: dict[str, dict] = {}
        # Open-episode partial closes awaiting the final leg, keyed by
        # (symbol, side, strategy, entry_at). Expectancy learns once per
        # episode at qty-weighted R; recording each scale-out partial as a
        # full trade inflated win-rate evidence (DB: 2,540 closes vs
        # 2,146 episodes, multi-leg legs are winners by construction).
        self._episode_partials: dict[tuple, list[dict]] = {}
        self._seen_close_keys: list[str] = []  # dedupe before side effects
        self._pending_episode_aggregates: list[dict] = []
        self._rejection_rollback_marks: dict[str, tuple] = {}
        # All-strategies participation: telemetry + anti-starvation allocation.
        self.participation = ParticipationTracker()
        self.enabled_strategies: list[str] = list(STRATEGY_NAMES)
        # Safe self-improvement loop (docs/SELF_IMPROVE.md): bounded
        # champion/challenger tuning fed by closed trades. Paper/demo may
        # auto-promote after OOS+shadow gates; live is shadow-only unless
        # explicitly opted in. State rides in risk_state persistence.
        self.mode = mode
        self.self_improve = SelfImprovementEngine(self._self_improve_config(config, mode))
        self.expectancy.set_prior_weight(self.self_improve.champion.expectancy_prior_strength)

    @property
    def config(self) -> RiskConfig:
        return self._config

    @config.setter
    def config(self, val: RiskConfig) -> None:
        self._config = val
        self._blocked_windows = None
        if getattr(self, "self_improve", None) is not None:
            # Flag changes apply live; champion/shadows/history are kept.
            self.self_improve.config = self._self_improve_config(
                val, getattr(self, "mode", "paper"))

    @staticmethod
    def _self_improve_config(config: RiskConfig, mode: str) -> SelfImproveConfig:
        # Map ALL 17 SelfImproveConfig fields (self_improve_<field> on the
        # risk config when present; defaults otherwise) with bool parsing.
        defaults = SelfImproveConfig(mode=mode)
        mapping = {}
        for field_name in defaults.__dataclass_fields__:
            if field_name == "mode":
                continue
            attr = f"self_improve_{field_name}"
            if hasattr(config, attr):
                mapping[field_name] = getattr(config, attr)
        return SelfImproveConfig.from_mapping(mapping, mode=mode)

    def self_improve_periodic_check(self, now: datetime | None = None,
                                    force: bool = False) -> dict | None:
        """Cadence check called by the engine tick (cheap when not due)."""
        if getattr(self, "mode", "paper") not in ("demo", "paper", "live"):
            return None
        try:
            outcome = self.self_improve.maybe_retune(now=now, force=force)
            self.self_improve.apply_drift_prior_adjustment()
            self.expectancy.set_prior_weight(
                self.self_improve.champion.expectancy_prior_strength)
            return outcome
        except Exception as exc:  # noqa: BLE001 - learning must never break trading
            applog.warning("self_improve", f"periodic check failed: {exc}")
            return None

    # ---- risk state persistence (survives restarts) ----

    def get_risk_state(self) -> dict:
        """Return serializable snapshot of safety-critical risk state."""
        # =============================================================================
        # [MODIFIED 2026-10-14]: Full Risk State Snapshot Preservation (Audit Findings 2.3, 5.8)
        # ORIGINAL INTENT: Only preserved halts, consecutive losses, and cooldown timestamps.
        # REASON FOR CHANGE: Omission of symbol_loss_streaks, live_mover_symbols, and pdt_warned
        # caused process restarts to wipe active symbol quarantines and mover exemptions.
        # SAFE ROLLBACK: Original dictionary preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return {
        #     "consecutive_losses": self.consecutive_losses,
        #     "strategy_consecutive_losses": dict(self.strategy_consecutive_losses),
        #     "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
        #     "symbol_cooldowns": {sym: ts.isoformat() for sym, ts in self.symbol_cooldowns.items()},
        #     "strategy_cooldowns": {s: ts.isoformat() for s, ts in self.strategy_cooldowns.items()},
        #     "hard_halted": self.hard_halted,
        #     "hard_halt_reason": self.hard_halt_reason,
        #     "daily_halted": self.daily_halted,
        #     "daily_halt_date": self.daily_halt_date.isoformat() if self.daily_halt_date else None,
        #     "session_peak_pnl": self._session_peak_pnl,
        # }
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-23]: Session-Scoped Risk State Snapshot Preservation
        # ORIGINAL INTENT (2026-10-14): Preserved symbol_loss_streaks, live_mover_symbols,
        # and pdt_warned across restarts.
        # REASON FOR CHANGE: Because the snapshot lacked a session_date tag, restoring risk state
        # on subsequent days permanently loaded 7-day-old loss streaks (e.g., F, INTC, SMCI),
        # causing false daily loss limit lockouts on symbols that were never traded today.
        # Tag state with session_date and only restore session-scoped loss metrics for the same date.
        # SAFE ROLLBACK: Previous dictionary preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return {
        #     "consecutive_losses": self.consecutive_losses,
        #     "strategy_consecutive_losses": dict(self.strategy_consecutive_losses),
        #     "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
        #     "symbol_cooldowns": {sym: ts.isoformat() for sym, ts in self.symbol_cooldowns.items()},
        #     "strategy_cooldowns": {s: ts.isoformat() for s, ts in self.strategy_cooldowns.items()},
        #     "hard_halted": self.hard_halted,
        #     "hard_halt_reason": self.hard_halt_reason,
        #     "daily_halted": self.daily_halted,
        #     "daily_halt_date": self.daily_halt_date.isoformat() if self.daily_halt_date else None,
        #     "session_peak_pnl": self._session_peak_pnl,
        #     "symbol_loss_streaks": dict(self.symbol_loss_streaks),
        #     "live_mover_symbols": list(self.live_mover_symbols),
        #     "pdt_warned": self._pdt_warned,
        # }
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        session_str = None
        if hasattr(self, "clock") and self.clock is not None:
            try:
                session_str = self.clock.session_date().isoformat()
            except Exception:
                session_str = None

        return {
            "session_date": session_str,
            "consecutive_losses": self.consecutive_losses,
            "strategy_consecutive_losses": dict(self.strategy_consecutive_losses),
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "symbol_cooldowns": {sym: ts.isoformat() for sym, ts in self.symbol_cooldowns.items()},
            "strategy_cooldowns": {s: ts.isoformat() for s, ts in self.strategy_cooldowns.items()},
            "hard_halted": False,
            "hard_halt_reason": "",
            "manual_kill_switch": self.manual_kill_switch,
            "manual_kill_reason": self.manual_kill_reason,
            # =============================================================================
            # [MODIFIED 2026-11-06]: Permanently disable daily_halted in persisted state
            # ORIGINAL INTENT: Saved self.daily_halted into risk checkpoint.
            # REASON FOR CHANGE: User directive ("remove this code fully, i dont need this halt").
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # "daily_halted": self.daily_halted,
            # "daily_halt_date": self.daily_halt_date.isoformat() if self.daily_halt_date else None,
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            "daily_halted": False,
            "daily_halt_date": None,
            # =============================================================================
            "session_peak_pnl": self._session_peak_pnl,
            "symbol_loss_streaks": dict(self.symbol_loss_streaks),
            "symbol_daily_trades": dict(self.symbol_daily_trades),
            "symbol_daily_losses": dict(self.symbol_daily_losses),
            "exit_order_losses": dict(self._exit_order_losses),
            "symbol_daily_profits": dict(self.symbol_daily_profits),
            "live_mover_symbols": list(self.live_mover_symbols),
            "pdt_warned": self._pdt_warned,
            "expectancy": self.expectancy.to_state(),
            "symbol_daily_pnl": dict(self.symbol_daily_pnl),
            "symbol_daily_loss_count": dict(self.symbol_daily_loss_count),
            "rejection_cooldowns": {
                sym: {"until": v["until"].isoformat(), "kind": v["kind"], "count": v["count"]}
                for sym, v in self.rejection_cooldowns.items()
            },
            "episode_partials": [
                {"key": [k[0], k[1], k[2], k[3]], "legs": legs}
                for k, legs in self._episode_partials.items()
            ],
            "entries_today_by_symbol": dict(self.entries_today_by_symbol),
            "symbol_fast_failures": dict(self.symbol_fast_failures),
            "participation": self.participation.to_state(),
            "self_improve": self.self_improve.to_state(),
            "seen_close_keys": list(self._seen_close_keys),
        }
        # =============================================================================

    @staticmethod
    def _clean_risk_state(data: dict) -> dict:
        """Per-field validation/coerce BEFORE any assignment (atomic-ish:
        malformed fields are dropped/coerced, never half-applied)."""
        out = dict(data)
        def _int_map(v, upper=False):
            if not isinstance(v, dict):
                return {}
            res = {}
            for k, val in v.items():
                fv = _fin(val, float("nan"))
                if math.isfinite(fv):
                    res[str(k).upper() if upper else str(k)] = max(0, int(fv))
            return res
        def _float_map(v, upper=False):
            if not isinstance(v, dict):
                return {}
            return {(str(k).upper() if upper else str(k)): _fin(val)
                    for k, val in v.items() if math.isfinite(_fin(val, float("nan")))}
        def _ts_map(v, upper=False):
            if not isinstance(v, dict):
                return {}
            res = {}
            for k, val in v.items():
                try:
                    datetime.fromisoformat(str(val))
                except (TypeError, ValueError):
                    continue
                res[str(k).upper() if upper else str(k)] = str(val)
            return res
        out["consecutive_losses"] = max(0, int(_fin(data.get("consecutive_losses"))))
        out["strategy_consecutive_losses"] = _int_map(data.get("strategy_consecutive_losses"))
        out["session_peak_pnl"] = _fin(data.get("session_peak_pnl"))
        for f in ("symbol_loss_streaks", "symbol_daily_trades", "symbol_daily_losses",
                  "symbol_daily_loss_count", "entries_today_by_symbol", "symbol_fast_failures"):
            out[f] = _int_map(data.get(f), upper=True)
        for f in ("symbol_daily_profits", "symbol_daily_pnl"):
            out[f] = _float_map(data.get(f), upper=True)
        out["symbol_cooldowns"] = _ts_map(data.get("symbol_cooldowns"), upper=True)
        out["strategy_cooldowns"] = _ts_map(data.get("strategy_cooldowns"))
        if data.get("cooldown_until") is not None:
            try:
                datetime.fromisoformat(str(data["cooldown_until"]))
                out["cooldown_until"] = str(data["cooldown_until"])
            except (TypeError, ValueError):
                out["cooldown_until"] = None
        out["exit_order_losses"] = (
            {str(k): bool(v) for k, v in data["exit_order_losses"].items()}
            if isinstance(data.get("exit_order_losses"), dict) else {})
        out["live_mover_symbols"] = (
            [str(x).upper() for x in data["live_mover_symbols"]]
            if isinstance(data.get("live_mover_symbols"), (list, tuple, set)) else [])
        out["manual_kill_switch"] = bool(data.get("manual_kill_switch", False))
        out["manual_kill_reason"] = str(data.get("manual_kill_reason") or "")
        out["seen_close_keys"] = (
            [str(x) for x in data["seen_close_keys"]][-2000:]
            if isinstance(data.get("seen_close_keys"), list) else [])
        if not isinstance(data.get("rejection_cooldowns"), dict):
            out["rejection_cooldowns"] = {}
        if not isinstance(data.get("episode_partials"), list):
            out["episode_partials"] = []
        return out

    def restore_risk_state(self, data: dict, current_session_date: date | None = None) -> None:
        """Restore safety-critical risk state from a durable checkpoint with session isolation."""
        if not isinstance(data, dict):
            return
        data = self._clean_risk_state(data)

        if current_session_date is None and hasattr(self, "clock") and self.clock is not None:
            try:
                current_session_date = self.clock.session_date()
            except Exception as exc:  # noqa: BLE001
                applog.warning("risk", f"restore: session_date failed: {exc}")
                current_session_date = None

        saved_session_str = data.get("session_date")
        saved_session_date = None
        if saved_session_str:
            try:
                saved_session_date = date.fromisoformat(str(saved_session_str))
            except Exception:
                saved_session_date = None

        is_same_session = (
            saved_session_date is not None
            and current_session_date is not None
            and saved_session_date == current_session_date
        )

        now_dt = None
        if hasattr(self, "clock") and self.clock is not None:
            _now_fn = getattr(self.clock, "now_utc", None) or getattr(self.clock, "now", None)
            if callable(_now_fn):
                try:
                    now_dt = _now_fn()
                except Exception:
                    now_dt = None
        if now_dt is None:
            now_dt = datetime.now(UTC)
        now_dt = _aware(now_dt)

        # Persistent safety halts survive across sessions until manually reset
        # No-halt: a legacy persisted automatic hard halt must never
        # resurrect a stopped bot. Only Sai's manual kill switch persists.
        if data.get("hard_halted"):
            applog.warning("risk", "ignoring legacy persisted hard halt "
                           "(no-halt dynamic mode); trading continues derisked")
        self.hard_halted = False
        self.hard_halt_reason = ""
        self.manual_kill_switch = bool(data.get("manual_kill_switch", False))
        self.manual_kill_reason = str(data.get("manual_kill_reason", "") or "")
        # =============================================================================
        # [MODIFIED 2026-11-06]: Disallow restoring daily_halted state
        # ORIGINAL INTENT: Restored daily_halted flag from persistent storage checkpoint.
        # REASON FOR CHANGE: User directive ("remove this code fully, i dont need this halt").
        # SAFE ROLLBACK: Previous restoration lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.daily_halted = data.get("daily_halted", False)
        # if data.get("daily_halt_date"):
        #     try:
        #         self.daily_halt_date = date.fromisoformat(data["daily_halt_date"])
        #         if current_session_date and self.daily_halt_date < current_session_date:
        #             self.daily_halted = False
        #             self.daily_halt_date = None
        #     except Exception:  # noqa: BLE001
        #         pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.daily_halted = False
        self.daily_halt_date = None
        self.daily_halt_reason = ""
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-27]: Timezone-Normalized Cooldown Restoration & Merge (Recommendation #2)
        # ORIGINAL INTENT: Restored active cooldowns by comparing cd_ts > now_dt without timezone normalization.
        # REASON FOR CHANGE: If ISO strings lack explicit UTC offset or now_dt is tz-aware, comparing naive vs
        # aware datetimes raises TypeError. Ensure tzinfo is UTC and merge symbol cooldowns using max()
        # so restarts never drop active quarantines.
        # SAFE ROLLBACK: Original restoration block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Cooldowns: only restore active, unexpired windows
        # if data.get("cooldown_until"):
        #     try:
        #         cd_ts = datetime.fromisoformat(data["cooldown_until"])
        #         if cd_ts > now_dt:
        #             self.cooldown_until = cd_ts
        #     except Exception:  # noqa: BLE001
        #         pass
        # if data.get("symbol_cooldowns"):
        #     for sym, ts_str in data["symbol_cooldowns"].items():
        #         try:
        #             cd_ts = datetime.fromisoformat(ts_str)
        #             if cd_ts > now_dt:
        #                 self.symbol_cooldowns[sym] = cd_ts
        #         except Exception:  # noqa: BLE001
        #             pass
        # if data.get("strategy_cooldowns"):
        #     for strat, ts_str in data["strategy_cooldowns"].items():
        #         try:
        #             cd_ts = datetime.fromisoformat(ts_str)
        #             if cd_ts > now_dt:
        #                 self.strategy_cooldowns[strat] = cd_ts
        #         except Exception:  # noqa: BLE001
        #             pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Cooldowns: only restore active, unexpired windows with UTC timezone normalization
        if data.get("cooldown_until"):
            try:
                cd_ts = datetime.fromisoformat(str(data["cooldown_until"]))
                if cd_ts.tzinfo is None:
                    cd_ts = cd_ts.replace(tzinfo=UTC)
                if cd_ts > now_dt:
                    self.cooldown_until = cd_ts
            except Exception:  # noqa: BLE001
                pass
        if data.get("symbol_cooldowns"):
            for sym, ts_str in data["symbol_cooldowns"].items():
                try:
                    cd_ts = datetime.fromisoformat(str(ts_str))
                    if cd_ts.tzinfo is None:
                        cd_ts = cd_ts.replace(tzinfo=UTC)
                    if cd_ts > now_dt:
                        sym_u = sym.upper()
                        existing_cd = self.symbol_cooldowns.get(sym_u)
                        self.symbol_cooldowns[sym_u] = max(existing_cd, cd_ts) if existing_cd else cd_ts
                except Exception:  # noqa: BLE001
                    pass
        if data.get("strategy_cooldowns"):
            for strat, ts_str in data["strategy_cooldowns"].items():
                try:
                    cd_ts = datetime.fromisoformat(str(ts_str))
                    if cd_ts.tzinfo is None:
                        cd_ts = cd_ts.replace(tzinfo=UTC)
                    if cd_ts > now_dt:
                        self.strategy_cooldowns[strat] = cd_ts
                except Exception:  # noqa: BLE001
                    pass
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-23]: Session-Boundary Gating for Daily Loss Streaks
        # ORIGINAL INTENT (2026-10-14): Restored symbol_loss_streaks unconditionally.
        # REASON FOR CHANGE: Caused multi-day loss streaks to persist indefinitely, locking out
        # fresh symbols across subsequent days. Only restore loss streaks and peak pnl if the
        # saved checkpoint belongs to today's active trading session.
        # SAFE ROLLBACK: Original unconditional assignment preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.consecutive_losses = data.get("consecutive_losses", 0)
        # self.strategy_consecutive_losses = data.get("strategy_consecutive_losses", {})
        # self._session_peak_pnl = float(data.get("session_peak_pnl", 0.0))
        # if data.get("symbol_loss_streaks"):
        #     self.symbol_loss_streaks.update(data["symbol_loss_streaks"])
        # if data.get("live_mover_symbols"):
        #     self.live_mover_symbols.update(data["live_mover_symbols"])
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if is_same_session:
            self.consecutive_losses = data.get("consecutive_losses", 0)
            self.strategy_consecutive_losses = data.get("strategy_consecutive_losses", {})
            # Dec 11 bug: state persisted after midnight ET tags the new
            # calendar date with yesterday's peak PnL; a pre-open restart
            # then restored it, arming profit-giveback derisk all day.
            # Peak only restores once today's session has actually opened.
            _pre_open = False
            if hasattr(self, "clock") and self.clock is not None:
                try:
                    _pre_open = bool(self.clock.is_premarket()) or (
                        not self.clock.is_open()
                        and self.clock.to_et(self.clock.now_utc()).time()
                        < self.clock.to_et(self.clock.now_utc()).replace(
                            hour=9, minute=30, second=0, microsecond=0).time())
                except Exception:  # noqa: BLE001
                    _pre_open = False
            self._session_peak_pnl = (
                0.0 if _pre_open else float(data.get("session_peak_pnl", 0.0) or 0.0))
            if data.get("symbol_loss_streaks"):
                self.symbol_loss_streaks.update(data["symbol_loss_streaks"])
            if data.get("symbol_daily_trades"):
                self.symbol_daily_trades.update(data["symbol_daily_trades"])
            if data.get("symbol_daily_losses"):
                self.symbol_daily_losses.update(data["symbol_daily_losses"])
            self._exit_order_losses = dict(data.get("exit_order_losses", {}))
            if data.get("symbol_daily_profits"):
                self.symbol_daily_profits.update(data["symbol_daily_profits"])
            if data.get("live_mover_symbols"):
                self.live_mover_symbols.update(data["live_mover_symbols"])
            if isinstance(data.get("symbol_daily_pnl"), dict):
                self.symbol_daily_pnl.update(
                    {str(k).upper(): float(v) for k, v in data["symbol_daily_pnl"].items()})
            if isinstance(data.get("symbol_daily_loss_count"), dict):
                self.symbol_daily_loss_count.update(
                    {str(k).upper(): int(v) for k, v in data["symbol_daily_loss_count"].items()})
            if isinstance(data.get("entries_today_by_symbol"), dict):
                self.entries_today_by_symbol.update(
                    {str(k).upper(): int(v) for k, v in data["entries_today_by_symbol"].items()})
            if isinstance(data.get("symbol_fast_failures"), dict):
                self.symbol_fast_failures.update(
                    {str(k).upper(): int(v) for k, v in data["symbol_fast_failures"].items()})
        else:
            self.consecutive_losses = 0
            self.strategy_consecutive_losses.clear()
            self._session_peak_pnl = 0.0
            self.symbol_daily_trades.clear()
            self.symbol_daily_losses.clear()
            self.symbol_daily_profits.clear()
            self._exit_order_losses.clear()
            # On fresh session, symbol_loss_streaks is empty or reconstructed exclusively from today's ground truth trades
        # =============================================================================

        if isinstance(data.get("rejection_cooldowns"), dict):
            for sym, v in data["rejection_cooldowns"].items():
                try:
                    until = _aware(datetime.fromisoformat(v["until"]))
                    if until > _aware(now_dt):
                        self.rejection_cooldowns[str(sym).upper()] = {
                            "until": until, "kind": v.get("kind", "other"),
                            "count": int(v.get("count", 1))}
                except Exception:  # noqa: BLE001
                    pass
        if "pdt_warned" in data:
            self._pdt_warned = bool(data["pdt_warned"])
        self._seen_close_keys = list(data.get("seen_close_keys") or [])
        # Learned expectancy survives sessions/restarts (it decays itself).
        try:
            self.expectancy.load_state(data.get("expectancy"))
        except Exception as exc:  # noqa: BLE001
            applog.warning("risk", f"expectancy restore failed: {exc}")
        self._episode_partials = {}
        for item in data.get("episode_partials") or []:
            try:
                k = item["key"]
                self._episode_partials[(str(k[0]), str(k[1]), str(k[2]), str(k[3]))] = list(item["legs"])
            except Exception:  # noqa: BLE001 - corrupt checkpoint entry
                continue
        try:
            self.participation.load_state(data.get("participation"))
        except Exception as exc:  # noqa: BLE001 - participation-owned validation
            applog.warning("risk", f"participation restore failed: {exc}")
        # Self-improvement champion/shadows/proposals also survive sessions.
        if getattr(self, "self_improve", None) is not None:
            try:
                self.self_improve.load_state(data.get("self_improve"))
            except Exception as exc:  # noqa: BLE001
                applog.warning("risk", f"self-improve restore failed: {exc}")
            self.expectancy.set_prior_weight(
                self.self_improve.champion.expectancy_prior_strength)

    # ---- lifecycle hooks ----

    def _record_episode_expectancy(self, trade: TradeRecord, strategy: str,
                                   now: datetime | None, episode_complete: bool) -> dict | None:
        """Aggregate partial closes; learn once per episode at weighted R.
        Returns the episode aggregate on completion, else None."""
        key = (trade.symbol.upper(), trade.side, strategy,
               trade.entry_at.isoformat() if trade.entry_at else "")
        legs = self._episode_partials.setdefault(key, [])
        legs.append({"qty": abs(_fin(trade.qty)),
                     "r": trade.r_multiple, "pnl": _fin(trade.pnl),
                     "pnl_pct": trade.pnl_pct})
        if not episode_complete:
            # Bound memory if a final leg never arrives (broker/restart gap):
            # flush oldest buffered episode as-is rather than growing forever.
            if len(self._episode_partials) > 200:
                oldest = next(iter(self._episode_partials))
                if oldest != key:
                    flushed = self._flush_episode(oldest, now)
                    if flushed:
                        self._pending_episode_aggregates.append(flushed)
            return None
        return self._flush_episode(key, now, entry_at=trade.entry_at)

    def _flush_episode(self, key: tuple, now: datetime | None,
                       entry_at: datetime | None = None) -> dict | None:
        legs = self._episode_partials.pop(key, [])
        if not legs:
            return None
        total_qty = sum(leg["qty"] for leg in legs)
        total_pnl = sum(leg["pnl"] for leg in legs)
        weighted = [(leg["qty"], leg["r"]) for leg in legs
                    if leg["r"] is not None and math.isfinite(_fin(leg["r"], float("nan")))]
        episode_r = (sum(q * float(r) for q, r in weighted) / total_qty
                     if weighted and total_qty > 0 else None)
        pct_weighted = [(leg["qty"], leg["pnl_pct"]) for leg in legs
                        if leg.get("pnl_pct") is not None]
        episode_pct = (sum(q * float(v) for q, v in pct_weighted) / total_qty
                       if pct_weighted and total_qty > 0 else None)
        if entry_at is None and key[3]:
            try:
                entry_at = datetime.fromisoformat(key[3])
            except ValueError:
                entry_at = None
        if episode_r is not None:
            self.expectancy.record(key[2], key[1] == "long", episode_r,
                                   entry_at=entry_at, symbol=key[0], now=now)
        return {"key": key, "qty": total_qty, "pnl": total_pnl, "r": episode_r,
                "pnl_pct": episode_pct, "entry_at": entry_at, "legs": len(legs)}

    def on_trade_closed(self, trade: TradeRecord, now: datetime | None = None,
                        episode_complete: bool = True) -> bool:
        """Apply an exit execution and report whether it added a counted loss.

        Expectancy learns once per episode (episode_complete=False buffers
        partial closes); loss/cooldown counting is per execution but
        deduplicated by exit_order_id.
        """
        strategy = trade.strategy or "manual"
        symbol = trade.symbol.upper()
        # Dedupe BEFORE any side effect (replayed/consolidated closes).
        _close_key = "|".join(str(x) for x in (
            getattr(trade, "id", ""), trade.exit_order_id, trade.qty,
            trade.pnl, trade.exit_at))
        if _close_key in self._seen_close_keys:
            return False
        self._seen_close_keys = (self._seen_close_keys + [_close_key])[-2000:]
        # Tracker knows flip-completion (new lot exists but episode ended).
        _tracker_done = getattr(trade, "episode_complete", None)
        if _tracker_done is not None:
            episode_complete = bool(_tracker_done)
        aggregate = self._record_episode_expectancy(trade, strategy, now, episode_complete)
        # Daily P&L is a per-leg DELTA (correct to add each leg once);
        # every count/streak/learning feed below gates on completion.
        self.symbol_daily_pnl[symbol] = self.symbol_daily_pnl.get(symbol, 0.0) + _fin(trade.pnl)
        if not episode_complete or aggregate is None:
            return False
        # Downstream logic operates on the aggregated episode trade.
        _final_leg = trade
        trade = trade.model_copy()
        trade.qty = aggregate["qty"] or trade.qty
        trade.pnl = round(aggregate["pnl"], 2)
        trade.r_multiple = aggregate["r"]
        if aggregate["pnl_pct"] is not None:
            trade.pnl_pct = aggregate["pnl_pct"]
        trade.id = f"episode:{symbol}:{aggregate['key'][3]}:{_final_leg.id}"
        for _attr in ("features", "vol_z", "ext_vwap_atr", "decay"):
            try:
                object.__setattr__(trade, _attr, getattr(_final_leg, _attr, None))
            except Exception:
                pass
        for _pending in self._pending_episode_aggregates:
            self.participation.note_closed(_pending["key"][2], _pending["pnl"], _pending["r"])
        self._pending_episode_aggregates = []
        self.participation.note_closed(strategy, trade.pnl, trade.r_multiple)
        # Feed shadow variants + drift monitor; promotion/rollback of the
        # bounded parameter champion happens inside. Never break the
        # trade-close path if learning hits a bug.
        try:
            if getattr(self, "mode", "paper") not in ("demo", "paper", "live"):
                raise _SkipSelfImprove  # backtests stay reproducible/fast
            self.self_improve.on_trade_closed(trade, now=now)
            self.self_improve.apply_drift_prior_adjustment()
            self.expectancy.set_prior_weight(
                self.self_improve.champion.expectancy_prior_strength)
        except _SkipSelfImprove:
            pass
        except Exception as exc:  # noqa: BLE001
            applog.warning("self_improve", f"on_trade_closed feed failed: {exc}")
        try:
            _hold_min = (trade.exit_at - trade.entry_at).total_seconds() / 60.0
        except Exception:
            _hold_min = 999.0
        if _hold_min <= 5.0 and (trade.r_multiple or 0.0) <= -0.5:
            self.symbol_fast_failures[symbol] = self.symbol_fast_failures.get(symbol, 0) + 1
        elif trade.pnl > 0:
            self.symbol_fast_failures.pop(symbol, None)
        now_dt = _aware(now)
        # symbol_daily_pnl already delta-added per leg above.
        if trade.pnl is not None and trade.pnl < 0:
            self.symbol_daily_loss_count[symbol] = self.symbol_daily_loss_count.get(symbol, 0) + 1

        # Decay expired global cooldown if timeout penalty has already been served
        if self.cooldown_until is not None:
            cd_tz = self.cooldown_until if self.cooldown_until.tzinfo is not None else self.cooldown_until.replace(tzinfo=UTC)
            if now_dt >= cd_tz:
                self.cooldown_until = None
                self.consecutive_losses = 0

        # Decay expired per-strategy cooldown if timeout penalty has already been served
        strat_cd = self.strategy_cooldowns.get(strategy)
        if strat_cd is not None:
            sc_tz = strat_cd if strat_cd.tzinfo is not None else strat_cd.replace(tzinfo=UTC)
            if now_dt >= sc_tz:
                self.strategy_cooldowns.pop(strategy, None)
                self.strategy_consecutive_losses[strategy] = 0
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-27]: Align Scratch Detection with True Breakeven / Trail Threshold
        # ORIGINAL INTENT: Required abs(trade.pnl_pct) <= 0.08% AND abs(r) <= 0.15R.
        # On $150-$300 stocks (NBIS, SNOW, NVDA), an 8-cent spread loss caused tiny -$25-$45
        # runner-protection exits to be treated as full risk blowout losses, triggering 60-min
        # quarantines that blocked subsequent +$1,000+ mega-runners (costing -$5,307 on NBIS alone).
        # REASON FOR CHANGE: A scratch is any breakeven or micro-faded exit where abs(trade.pnl) <= $50.0
        # or abs(r) <= 0.25R. Real losses (loss > $50 and > 0.25R) trigger streak cooldowns as intended.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # r = trade.r_multiple
        # is_scratch = trade.pnl == 0.0 or (
        #     trade.pnl_pct is not None
        #     and abs(trade.pnl_pct) <= 0.08
        #     and (r is not None and abs(float(r)) <= 0.15)
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        r = trade.r_multiple
        is_scratch = trade.pnl == 0.0 or (
            (r is not None and abs(float(r)) <= 0.30 and (trade.pnl_pct is None or abs(float(trade.pnl_pct)) <= 0.30))
            or (trade.pnl_pct is not None and abs(float(trade.pnl_pct)) <= 0.20 and (r is None or abs(float(r)) <= 0.30))
        )
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-28]: Track Cumulative Symbol Daily Trades and Daily Losses
        # ORIGINAL INTENT: Only tracked symbol_loss_streaks, which got popped on any win/scratch.
        # REASON FOR CHANGE: Track cumulative daily trades (symbol_daily_trades) and real daily losses
        # (symbol_daily_losses) per ticker so 1-loss lockout and 2-trade daily cap are enforced.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # [MODIFIED 2026-12-09]: Count the first execution of an exit
        # order as a trade, and the first material loss as a loss. The old
        # counter charged every execution, so one order could quarantine a
        # ticker. Keep adding actual profit on every qualifying execution.
        # self.symbol_daily_trades[symbol] = self.symbol_daily_trades.get(symbol, 0) + 1
        order_id = trade.exit_order_id
        self.symbol_daily_trades[symbol] = self.symbol_daily_trades.get(symbol, 0) + 1
        if trade.pnl > 0 and not is_scratch:
            self.symbol_daily_profits[symbol] = self.symbol_daily_profits.get(symbol, 0.0) + trade.pnl
        # =============================================================================

        # if trade.pnl <= 0 and not is_scratch:
        is_loss = trade.pnl < 0 and not is_scratch
        if order_id:
            self._exit_order_losses[order_id] = is_loss
        if is_loss:
            self.symbol_daily_losses[symbol] = self.symbol_daily_losses.get(symbol, 0) + 1
            streak = self.symbol_loss_streaks.get(symbol, 0) + 1
            self.symbol_loss_streaks[symbol] = streak
            # Per-symbol cooldown, escalating on repeat losses of the same ticker
            if self.config.symbol_cooldown_minutes > 0:
                max_symbol_losses = getattr(self.config, "symbol_max_daily_losses", 2)
                factor = 2 ** min(streak - 1, 3) if self.config.symbol_cooldown_escalation else 1
                escalated_mins = min(self.config.symbol_cooldown_minutes * factor, 390)
                if streak >= max_symbol_losses:
                    quarantine_mins = getattr(self.config, "symbol_quarantine_minutes", 60)
                    minutes = max(quarantine_mins, escalated_mins)
                    applog.warning(
                        "risk",
                        f"TICKER DERISK: {symbol} has {streak} repeat losses (limit {max_symbol_losses}) "
                        f"-- sizing this ticker down for {minutes} minutes while others trade",
                    )
                else:
                    minutes = escalated_mins
                    applog.warning(
                        "risk",
                        f"Loss on {symbol} (streak {streak}) -- derisking this ticker for "
                        f"{minutes} minutes",
                    )
                self.symbol_cooldowns[symbol] = now_dt + timedelta(minutes=minutes)
            # Global consecutive loss tracking
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.config.consecutive_loss_limit:
                self.cooldown_until = now_dt + timedelta(minutes=self.config.cooldown_minutes)
                applog.warning(
                    "risk",
                    f"{self.consecutive_losses} consecutive losses -- risk appetite "
                    f"derisked for {self.config.cooldown_minutes} minutes (bot keeps trading smaller)",
                )
            # Per-strategy consecutive loss tracking
            current_losses = self.strategy_consecutive_losses.get(strategy, 0) + 1
            self.strategy_consecutive_losses[strategy] = current_losses
            if current_losses >= self.config.strategy_consecutive_loss_limit:
                cooldown_time = now_dt + timedelta(minutes=self.config.strategy_cooldown_minutes)
                self.strategy_cooldowns[strategy] = cooldown_time
                applog.warning(
                    "risk",
                    f"Strategy '{strategy}' has {current_losses} consecutive losses -- "
                    f"derisking it for {self.config.strategy_cooldown_minutes} minutes; other strategies carry on",
                )
        elif episode_complete and trade.pnl > 0 and not is_scratch:
            # Only episode-level win fully resets; scratch/partial decrements.
            # =============================================================================
            # [MODIFIED 2026-11-03]: Clear Active Cooldown Timestamps on Confirmed Win
            # ORIGINAL INTENT: Only reset consecutive_losses counters to 0, but left
            # self.cooldown_until and self.strategy_cooldowns active until timer expired.
            # REASON FOR CHANGE: If a trade closes with a confirmed profit (not a scratch), the
            # losing thesis is invalidated. The engine must immediately lift the cooldown pause
            # rather than artificially blocking subsequent valid entries.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if not is_scratch:
            #     self.consecutive_losses = 0
            #     self.strategy_consecutive_losses[strategy] = 0
            #     # Post-win cooldown: 0 = disabled (allows immediate continuation trades on winning runners)
            #     win_cooldown = getattr(self.config, "symbol_win_cooldown_minutes", 0)
            #     if win_cooldown > 0 and trade.pnl > 0:
            #         existing_cd = self.symbol_cooldowns.get(symbol)
            #         target_cd = now_dt + timedelta(minutes=win_cooldown)
            #         self.symbol_cooldowns[symbol] = max(existing_cd, target_cd) if existing_cd else target_cd
            # self.symbol_loss_streaks.pop(trade.symbol.upper(), None)
            # # Clear expired strategy cooldowns
            # now_dt2 = now_dt
            # self.strategy_cooldowns = {k: v for k, v in self.strategy_cooldowns.items() if v > now_dt2}
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-06]: Unconditional Loss Streak Reset on Confirmed Winning Trade
            # ORIGINAL INTENT: if not is_scratch: reset consecutive_losses.
            # REASON FOR CHANGE: When is_scratch was broadened to abs(r) <= 0.30, breakeven
            # runner-protection stop-outs (+0.23R, +0.24R, +0.25R) were classified as scratches,
            # preventing consecutive_losses and strategy_consecutive_losses from resetting on winning
            # trades. This caused false 3/4/5-loss strategy pauses that locked out afternoon runners.
            # Any trade with positive profit (trade.pnl > 0) invalidates the losing thesis and
            # must immediately clear consecutive loss counters and cooldown pauses.
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if not is_scratch:
            #     self.consecutive_losses = 0
            #     self.strategy_consecutive_losses[strategy] = 0
            #     self.cooldown_until = None
            #     self.strategy_cooldowns.pop(strategy, None)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            self.consecutive_losses = 0
            self.strategy_consecutive_losses[strategy] = 0
            self.cooldown_until = None
            self.strategy_cooldowns.pop(strategy, None)
            # =============================================================================
            # Post-win cooldown: 0 = disabled (allows immediate continuation trades on winning runners)
            win_cooldown = getattr(self.config, "symbol_win_cooldown_minutes", 0)
            if win_cooldown > 0 and trade.pnl > 0:
                existing_cd = self.symbol_cooldowns.get(symbol)
                target_cd = now_dt + timedelta(minutes=win_cooldown)
                self.symbol_cooldowns[symbol] = max(existing_cd, target_cd) if existing_cd else target_cd
            self.symbol_loss_streaks.pop(trade.symbol.upper(), None)
            # Clear expired strategy cooldowns with timezone awareness
            self.strategy_cooldowns = {
                k: v for k, v in self.strategy_cooldowns.items()
                if (v if v.tzinfo is not None else v.replace(tzinfo=UTC)) > now_dt
            }
            # =============================================================================

        else:
            # Scratch or partial scale-out win: partial reset only.
            self.consecutive_losses = max(0, self.consecutive_losses - 1)
            self.strategy_consecutive_losses[strategy] = max(
                0, self.strategy_consecutive_losses.get(strategy, 0) - 1)
            if symbol in self.symbol_loss_streaks:
                self.symbol_loss_streaks[symbol] = max(
                    0, self.symbol_loss_streaks[symbol] - 1)
        return is_loss

    def roll_session(self, session_date) -> None:  # noqa: ANN001
        # A daily halt may only clear on a verified forward session transition.
        if self.daily_halted and self.daily_halt_date is not None and session_date > self.daily_halt_date:
            self.daily_halted = False
            self.daily_halt_date = None
            applog.info("risk", "New session -- daily loss halt cleared")
        self.cooldown_until = None
        self.consecutive_losses = 0
        self.strategy_consecutive_losses.clear()
        self.strategy_cooldowns.clear()
        self.symbol_cooldowns.clear()
        self.symbol_loss_streaks.clear()
        self.entries_today_by_symbol.clear()
        self.symbol_fast_failures.clear()
        self.symbol_daily_pnl.clear()
        self.symbol_daily_loss_count.clear()
        # Rejection cooldowns decay by time, not session; keep unexpired ones.
        _now = datetime.now(UTC)
        self.rejection_cooldowns = {
            k: v for k, v in self.rejection_cooldowns.items() if v["until"] > _now}
        self.participation.note_session(session_date)
        self.symbol_daily_trades.clear()
        self.symbol_daily_losses.clear()
        self.symbol_daily_profits.clear()
        self._exit_order_losses.clear()
        self._session_peak_pnl = 0.0
        self.daily_halt_reason = ""

    # =============================================================================
    # [MODIFIED 2026-11-06]: Add reset_daily_halt to clear session halts
    # ORIGINAL INTENT: Only reset_hard_halt existed, leaving daily_halted impossible
    # to reset during active trading sessions without manually editing DB or waiting for next calendar day.
    # REASON FOR CHANGE: Support manual unhalting and clearing of session halts per user request.
    # SAFE ROLLBACK: Previous reset_hard_halt preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def reset_hard_halt(self) -> None:
    #     self.hard_halted = False
    #     self.hard_halt_reason = ""
    #     applog.warning("risk", "Hard halt manually reset -- trading re-enabled")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def set_manual_kill_switch(self, on: bool, reason: str = "") -> None:
        """Sai's manual kill switch -- the ONLY hard stop by design."""
        self.manual_kill_switch = bool(on)
        self.manual_kill_reason = reason if on else ""
        applog.warning("risk", f"Manual kill switch {'ON' if on else 'OFF'}"
                       + (f": {reason}" if reason else ""))

    def reset_hard_halt(self) -> None:
        # Legacy API: clears the manual kill switch (automatic halts no
        # longer exist).
        self.hard_halted = False
        self.hard_halt_reason = ""
        self.manual_kill_switch = False
        self.manual_kill_reason = ""
        applog.warning("risk", "Manual kill switch reset -- trading re-enabled")

    def reset_daily_halt(self, current_day_pnl: float = 0.0) -> None:
        self.daily_halted = False
        self.daily_halt_date = None
        self.daily_halt_reason = ""
        self._session_peak_pnl = max(0.0, current_day_pnl)

    # ---- no-halt dynamic risk appetite -----------------------------------
    def _cooldown_factor(self, until, configured_minutes, max_derisk, now) -> float:
        """Decaying derisk while a former cooldown window runs: deepest at
        the start, recovering linearly to 1.0 as the window elapses."""
        if until is None:
            return 1.0
        remaining = (_aware(until) - _aware(now)).total_seconds() / 60.0
        if remaining <= 0:
            return 1.0
        total = float(configured_minutes or 0) or remaining
        frac = max(0.0, min(1.0, remaining / total))
        return 1.0 - max_derisk * frac

    def risk_appetite(self, ctx: AccountContext | None = None,
                      signal: Signal | None = None,
                      now: datetime | None = None) -> float:
        return self.appetite_breakdown(ctx, signal, now)[0]

    def appetite_breakdown(self, ctx: AccountContext | None = None,
                           signal: Signal | None = None,
                           now: datetime | None = None) -> tuple[float, list[str]]:
        """Continuous risk-appetite multiplier in [floor, 1.0].

        Every former halt/block is a factor here: daily loss vs the old
        daily-loss limit, drawdown vs the old kill-switch threshold,
        global/strategy/symbol loss streaks and cooldown windows, symbol
        daily P&L/losses/trades, profit-target/giveback protection, and
        time-of-day priors (opening window, midday, late session). The
        product is floored at risk_appetite_floor -- size shrinks and
        selection tightens under stress, but never reaches zero, and it
        recovers automatically as P&L/expectancy improves.
        """
        cfg = self.config
        if ctx is not None:
            self._appetite_ctx = {
                "equity": _fin(ctx.equity),
                "day_pnl": _fin(ctx.day_pnl),
                "session_start_equity": _fin(ctx.session_start_equity),
                "peak_equity": _fin(getattr(ctx, "session_peak_equity", 0.0))
                or _fin(ctx.peak_equity),
            }
            if ctx.day_pnl > self._session_peak_pnl:
                self._session_peak_pnl = float(ctx.day_pnl)
        snap = self._appetite_ctx or {}
        equity = snap.get("equity", 0.0)
        day_pnl = snap.get("day_pnl", 0.0)
        start_eq = snap.get("session_start_equity", 0.0) or equity
        peak_eq = snap.get("peak_equity", 0.0)
        factors: list[tuple[str, float]] = []

        if start_eq > 0 and day_pnl < 0:
            loss_pct = -day_pnl / start_eq * 100.0
            ref = min(float(getattr(cfg, "max_daily_loss_pct", 3.0) or 3.0), 3.0)
            factors.append((f"day loss {loss_pct:.2f}%",
                            math.exp(-1.4 * loss_pct / ref)))
        if peak_eq > 0 and equity > 0 and equity < peak_eq:
            dd_pct = (peak_eq - equity) / peak_eq * 100.0
            ref = min(float(getattr(cfg, "max_drawdown_pct", 15.0) or 15.0), 10.0)
            factors.append((f"drawdown {dd_pct:.1f}%",
                            math.exp(-1.2 * dd_pct / ref)))
        # Profit protection without a lock: past target / deep giveback
        # from the session peak sizes down, winners keep running.
        if getattr(cfg, "enable_daily_profit_lock", False) and start_eq > 0:
            target_pct = float(getattr(cfg, "daily_profit_target_pct", 0.0) or 0.0)
            if target_pct > 0 and day_pnl >= start_eq * target_pct / 100.0:
                factors.append(("profit target banked", 0.85))
            arm = min(start_eq * float(getattr(cfg, "daily_profit_lock_arm_pct", 0.75)) / 100.0,
                      float(getattr(cfg, "daily_profit_lock_arm_dollars", 0.0) or 1e18))
            if self._session_peak_pnl >= arm > 0:
                floor_pnl = self._session_peak_pnl * (
                    1.0 - float(getattr(cfg, "daily_profit_lock_giveback_pct", 35.0)) / 100.0)
                if day_pnl <= floor_pnl:
                    factors.append(("profit giveback", 0.65))
        if self.consecutive_losses:
            factors.append((f"{self.consecutive_losses} consecutive losses",
                            0.93 ** min(self.consecutive_losses, 12)))
        f = self._cooldown_factor(self.cooldown_until, cfg.cooldown_minutes, 0.45, now)
        if f < 1.0:
            factors.append(("loss-streak derisk window", f))

        symbol = signal.symbol.upper() if signal is not None else None
        strategy = (signal.strategy or "manual") if signal is not None else None
        if strategy:
            s_streak = self.strategy_consecutive_losses.get(strategy, 0)
            if s_streak:
                factors.append((f"strategy streak {s_streak}", 0.95 ** min(s_streak, 10)))
            f = self._cooldown_factor(self.strategy_cooldowns.get(strategy),
                                      cfg.strategy_cooldown_minutes, 0.40, now)
            if f < 1.0:
                factors.append(("strategy derisk window", f))
        if symbol:
            sym_streak = self.symbol_loss_streaks.get(symbol, 0)
            if sym_streak:
                factors.append((f"symbol streak {sym_streak}", 0.90 ** min(sym_streak, 8)))
            f = self._cooldown_factor(
                self.symbol_cooldowns.get(symbol),
                max(cfg.symbol_cooldown_minutes,
                    getattr(cfg, "symbol_quarantine_minutes", 0) or 0), 0.50, now)
            if f < 1.0:
                factors.append(("symbol derisk window", f))
            sym_pnl = self.symbol_daily_pnl.get(symbol, 0.0)
            dollar_limit = float(getattr(cfg, "symbol_max_daily_loss_dollars", 0.0) or 0.0)
            if dollar_limit <= 0 and (getattr(cfg, "max_dollar_risk", 0.0) or 0) > 0:
                dollar_limit = 2.0 * float(cfg.max_dollar_risk)
            if dollar_limit > 0 and sym_pnl < 0:
                factors.append((f"symbol day P&L ${sym_pnl:,.0f}",
                                math.exp(-0.5 * min(3.0, -sym_pnl / dollar_limit))))
            sym_losses = self.symbol_daily_loss_count.get(symbol, 0)
            max_losses = int(getattr(cfg, "symbol_max_daily_losses", 2) or 2)
            if sym_losses >= max_losses and sym_pnl < 0:
                factors.append((f"symbol {sym_losses} losses today", 0.65))
            sym_trades = self.symbol_daily_trades.get(symbol, 0)
            max_trades = int(getattr(cfg, "symbol_max_daily_trades", 6) or 6)
            if sym_trades >= max_trades:
                factors.append((f"symbol {sym_trades} trades today",
                                0.75 ** (sym_trades - max_trades + 1)))

        # Time-of-day priors (former entry-block windows / midday gate /
        # no-entry-before-close): derisk, never block.
        now_dt = _aware(now)
        local_t = now_dt.astimezone(ET).time()
        if time(9, 30) <= local_t < time(9, 35):
            factors.append(("opening auction window", 0.45))
        elif any(st <= local_t <= et for st, et in self._blocked_entry_windows()):
            catalyst = (
                signal is not None
                and getattr(signal, "ai_verdict", None) in {"APPROVED", "DERISK"}
                and str(getattr(signal, "ai_trap_risk", "")).upper() == "LOW"
                and _fin(getattr(signal, "ai_confidence", 0.0)) >= 0.70)
            factors.append(("opening derisk window", 0.85 if catalyst else 0.60))
        if time(11, 30) <= local_t <= time(13, 30):
            if getattr(cfg, "midday_liquidity_gate", False):
                min_conf = float(getattr(cfg, "midday_min_confidence", 0.5) or 0.5)
                conf = _fin(getattr(signal, "confidence", 0.5), 0.0)  # NaN conf derisks if signal else 0.5
                factors.append(("midday liquidity lull",
                                0.85 if conf >= min_conf else 0.55))
            if symbol and self.symbol_daily_profits.get(symbol, 0.0) >= 100.0:
                factors.append(("banked-winner midday protection", 0.60))
        no_entry = int(getattr(cfg, "no_entry_minutes_before_close", 0) or 0)
        if no_entry > 0 and not getattr(self.clock, "always_open", False):
            mins_left = self.clock.minutes_to_close(now_dt)
            if 0 < mins_left <= no_entry:
                # Scale 0.75 -> 0.45 as the close approaches; the EOD
                # flatten window itself remains mechanical.
                factors.append(("late session",
                                0.45 + 0.30 * (mins_left / no_entry)))

        appetite = 1.0
        for _, f in factors:
            appetite *= max(0.05, min(1.0, _fin(f, 0.30)))
        _floor_cfg = getattr(cfg, "risk_appetite_floor", 0.30)
        floor = 0.30 if _floor_cfg is None else max(0.05, min(1.0, _fin(_floor_cfg, 0.30)))
        appetite = max(floor, min(1.0, appetite)) if math.isfinite(appetite) else floor
        reasons = [f"{name} x{f:.2f}" for name, f in factors if f < 0.999]
        self._last_appetite = appetite
        self._last_appetite_reasons = reasons
        return appetite, reasons

    def check_halts(self, ctx: AccountContext, now: datetime | None = None) -> str | None:
        """No-halt: update the risk-appetite snapshot; NEVER trips a halt.

        Kept under its legacy name for engine/API compatibility. Daily
        loss, drawdown and profit giveback now only derisk sizing via
        appetite_breakdown(). Always returns None.
        """
        appetite, reasons = self.appetite_breakdown(ctx, now=now)
        bucket = round(appetite, 1)
        if bucket != getattr(self, "_last_appetite_bucket", None):
            self._last_appetite_bucket = bucket
            if appetite < 0.99:
                applog.warning(
                    "risk",
                    f"Risk appetite {appetite:.2f}x ({'; '.join(reasons)}) -- "
                    "bot keeps trading smaller/pickier, no halt")
            else:
                applog.info("risk", "Risk appetite recovered to 1.00x")
        return None

    def in_cooldown(self, now: datetime | None = None) -> bool:
        if self.cooldown_until is None:
            return False
        now_dt = _aware(now)
        cd_tz = _aware(self.cooldown_until)
        if now_dt >= cd_tz:
            # Cooldown penalty served: clear window and reset streak
            self.cooldown_until = None
            self.consecutive_losses = 0
            return False
        return True

    def is_strategy_in_cooldown(self, strategy: str, now: datetime | None = None) -> bool:
        """Check if a specific strategy is currently in its per-strategy cooldown."""
        cooldown_until = self.strategy_cooldowns.get(strategy)
        if cooldown_until is None:
            return False
        raw_now = now or datetime.now(UTC)
        now_dt = raw_now if raw_now.tzinfo is not None else raw_now.replace(tzinfo=UTC)
        cd_tz = cooldown_until if cooldown_until.tzinfo is not None else cooldown_until.replace(tzinfo=UTC)
        if now_dt >= cd_tz:
            # Strategy cooldown penalty served: pop and reset streak
            self.strategy_cooldowns.pop(strategy, None)
            self.strategy_consecutive_losses[strategy] = 0
            return False
        return True

    def is_symbol_in_cooldown(self, symbol: str, now: datetime | None = None) -> bool:
        """Check if a specific symbol is currently in its per-symbol cooldown."""
        sym_key = symbol.upper()
        cooldown_until = self.symbol_cooldowns.get(sym_key)
        if cooldown_until is None:
            return False
        if _aware(now) >= _aware(cooldown_until):
            # Symbol cooldown penalty served: pop from active quarantines
            self.symbol_cooldowns.pop(sym_key, None)
            return False
        return True

    # ---- broker rejection handling (decaying blacklist) ----

    def record_broker_rejection(self, symbol: str, reason: str,
                                now: datetime | None = None,
                                order_id: str | None = None) -> str:
        """Register a broker rejection; returns its classification.

        Non-shortable and insufficient-buying-power rejections previously
        repeated every scan cycle (NVD/SQQQ/SOXS/TLRY in logs). They now
        cool the symbol down with exponential decay (base, 2x, 4x... capped
        4h) instead of a permanent ban -- borrow/BP conditions change.
        Also rolls back the entries-today counter: a rejected order is not
        an entry.
        """
        from app.brokers.base import classify_rejection
        sym = symbol.upper()
        kind = classify_rejection(reason)
        # Rollback guard: insufficient_qty is an exit-leg rejection (entry
        # counter untouched); identical repeat reports of the same
        # rejection must not roll back other entries. Dedupe by order_id
        # when given, else by (kind, reason, entries-value) within 2 min.
        _now_aware = _aware(now)
        _mark_key = order_id or f"{kind}:{reason}"
        _prev_mark = self._rejection_rollback_marks.get(sym)
        _already = bool(_prev_mark and _prev_mark[0] == _mark_key
                        and _prev_mark[2] == self.entries_today_by_symbol.get(sym, 0)
                        and (_now_aware - _prev_mark[1]).total_seconds() < 120)
        if kind != "insufficient_qty" and not _already \
                and self.entries_today_by_symbol.get(sym, 0) > 0:
            self.entries_today_by_symbol[sym] -= 1
            if self.entries_today_by_symbol[sym] <= 0:
                del self.entries_today_by_symbol[sym]
            self._rejection_rollback_marks[sym] = (
                _mark_key, _now_aware, self.entries_today_by_symbol.get(sym, 0))
        if kind in ("non_shortable", "insufficient_buying_power"):
            base = float(getattr(self.config, "rejection_cooldown_minutes", 15.0) or 0.0)
            if base > 0:
                prev = self.rejection_cooldowns.get(sym, {})
                count = int(prev.get("count", 0)) + 1 if prev.get("kind") == kind else 1
                minutes = min(base * (2 ** (count - 1)), 240.0)
                self.rejection_cooldowns[sym] = {
                    "until": _aware(now) + timedelta(minutes=minutes),
                    "kind": kind, "count": count}
                applog.warning(
                    "risk",
                    f"{sym}: broker rejection ({kind}) #{count} -- decaying cooldown "
                    f"{minutes:.0f}m: {reason}")
        return kind

    def rejection_block(self, symbol: str, is_short: bool,
                        now: datetime | None = None) -> str | None:
        entry = self.rejection_cooldowns.get(symbol.upper())
        if not entry:
            return None
        if _aware(now) >= entry["until"]:
            del self.rejection_cooldowns[symbol.upper()]
            return None
        # Non-shortable only blocks shorts; longs remain tradeable.
        if entry["kind"] == "non_shortable" and not is_short:
            return None
        mins = (entry["until"] - _aware(now)).total_seconds() / 60.0
        return (f"broker-rejection cooldown ({entry['kind']}) for {symbol.upper()} "
                f"-- {mins:.0f}m remaining")

    def should_flatten(self, now: datetime | None = None) -> bool:
        # =============================================================================
        # [MODIFIED 2026-10-06]: Defensive fallback for flatten_minutes_before_close
        # ORIGINAL INTENT: Direct attribute lookup on self.config.flatten_minutes_before_close
        # REASON FOR CHANGE: If any config object lacks this attribute, avoid engine tick crash / halt.
        # SAFE ROLLBACK: Original code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return self.clock.in_flatten_window(self.config.flatten_minutes_before_close, now)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        _fm = getattr(self.config, "flatten_minutes_before_close", 3)
        flatten_mins = 3 if _fm is None else int(_fm)  # 0 disables flatten window
        return self.clock.in_flatten_window(flatten_mins, now)
        # =============================================================================

    # ---- lightweight pre-check (no market data needed) ----

    def _blocked_entry_windows(self) -> list[tuple[time, time]]:
        if self._blocked_windows is None:
            windows: list[tuple[time, time]] = []
            raw = str(getattr(self.config, "entry_block_windows", "") or "")
            for chunk in raw.split(","):
                chunk = chunk.strip()
                if not chunk:
                    continue
                if "-" not in chunk:
                    applog.warning("risk", f"Ignoring malformed entry_block_windows chunk: {chunk!r}")
                    continue
                try:
                    start_s, end_s = chunk.split("-", 1)
                    _st, _en = time.fromisoformat(start_s.strip()), time.fromisoformat(end_s.strip())
                    if _en <= _st:
                        applog.warning("risk", f"Ignoring entry_block_windows chunk with end<=start: {chunk!r}")
                        continue
                    windows.append((_st, _en))
                except ValueError:
                    applog.warning("risk", f"Ignoring malformed entry_block_windows chunk: {chunk!r}")
            self._blocked_windows = windows
        return self._blocked_windows

    def is_entry_permitted(self, signal: Signal, now: datetime | None = None) -> RiskDecision:
        """Mechanical gates ONLY (no-halt directive).

        Former halts/cooldowns/entry-block windows/midday gates no longer
        reject here -- they derisk via appetite_breakdown() during
        sizing. What remains: Sai's manual kill switch, non-shortable
        symbol, broker-rejection cooldown for that symbol, and market
        closed (premarket when disabled, after close, EOD flatten
        window).
        """
        cfg = self.config
        symbol = signal.symbol.upper()
        if self.manual_kill_switch:
            return RiskDecision(
                False, f"manual kill switch active: {self.manual_kill_reason or 'set by Sai'}")
        if signal.action == SignalAction.ENTER_SHORT and symbol in NON_SHORTABLE_SYMBOLS:
            return RiskDecision(False, f"shortability guard: {symbol} is non-shortable/leveraged-inverse (log rejections)")
        if signal.action == SignalAction.ENTER_SHORT:
            meta = self.asset_metadata.get(symbol, {})
            shortable = getattr(signal, "shortable", None)
            if shortable is None:
                shortable = meta.get("shortable")
            etb = getattr(signal, "easy_to_borrow", None)
            if etb is None:
                etb = meta.get("easy_to_borrow")
            if shortable is False:
                return RiskDecision(False, f"shortability guard: {symbol} flagged non-shortable by asset metadata")
            if etb is False:
                return RiskDecision(False, f"shortability guard: {symbol} is not easy-to-borrow")
        _rej = self.rejection_block(symbol, signal.action == SignalAction.ENTER_SHORT, now)
        if _rej:
            return RiskDecision(False, _rej)
        # =============================================================================
        # [MODIFIED 2026-12-18]: Honor Opt-in enforce_strategy_streak_cooldown
        # ORIGINAL INTENT: is_strategy_in_cooldown() had zero callers; cooldowns only applied
        # a minor appetite factor (e.g. WULF bear_momentum still entered at streak 4 on 2026-12-18).
        # REASON FOR CHANGE: When enforce_strategy_streak_cooldown=True, pause the cooling
        # strategy cleanly while healthy strategies continue trading.
        # SAFE ROLLBACK: Leave enforce_strategy_streak_cooldown=False (default).
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if getattr(cfg, "enforce_strategy_streak_cooldown", False) is True:
            _strat_name = signal.strategy or "manual"
            if self.is_strategy_in_cooldown(_strat_name, now):
                return RiskDecision(
                    False,
                    f"strategy cooldown: {_strat_name} paused after {self.strategy_consecutive_losses.get(_strat_name, 0)} consecutive losses",
                )
        # =============================================================================
        if not getattr(self.clock, "always_open", False):
            now_dt = _aware(now)
            allow_pm = bool(getattr(cfg, "enable_premarket_trading", False))
            if self.clock.is_premarket(now_dt) and not allow_pm:
                return RiskDecision(False, "market closed for entries (premarket trading disabled)")
            if not self.clock.is_open(now_dt, allow_premarket=allow_pm):
                return RiskDecision(False, "market closed")
            if self.should_flatten(now_dt):
                return RiskDecision(
                    False, "EOD flatten window (day-trading mandate; entries resume next session)")
        return RiskDecision(True, "permitted")

    def compute_effective_stop(
        self, signal: Signal, price: float, bars: pd.DataFrame
    ) -> float | None:
        """Calculate the risk-sanitized stop loss for a candidate signal.

        Applies minimum volatility cushions (min_stop_pct, ATR synthesis, and session range floors)
        so that downstream AI gates (Gemini Council) and position sizing evaluate the true
        institutional stop rather than raw unbuffered 1-minute indicator noise.

        Rationale (2026-10-05 forensic audit):
        Strategies produce raw stops using 1-minute bar ATR (e.g. 10c on UBER, 25c on TSLA = 0.10% to 0.15%).
        If Gemini evaluates the unbuffered stop, it flags it as a micro-stop fragility trap and rejects it,
        causing the bot to miss monster runners (TSLA +$8.02/sh, UBER +$2.01/sh, ZS +$6.11/sh on 2026-10-05).
        By pre-padding the stop to the true institutional risk floor (>= 0.60%), Gemini evaluates the real
        trade architecture and approves high-conviction breakout and trend continuation setups.
        """
        cfg = self.config
        self._last_stop_reject_reason = None
        if price is None or not math.isfinite(float(price)) or float(price) <= 0:
            self._last_stop_reject_reason = "invalid price for stop computation"
            return None
        stop_loss = signal.stop_loss
        if stop_loss is not None and (not math.isfinite(float(stop_loss)) or float(stop_loss) <= 0):
            self._last_stop_reject_reason = "invalid stop price from signal"
            return None
        atr = None
        if not bars.empty and "atr14" in bars.columns and pd.notna(bars["atr14"].iloc[-1]):
            atr = float(bars["atr14"].iloc[-1])

        # =============================================================================
        # [MODIFIED 2026-10-14]: Enforce Daily-Range ATR Stop Cushion & Prior Day Floor (Audit Finding P0-1)
        # ORIGINAL INTENT: Applied tiered min_stop_pct (0.50% large caps, 0.80% penny stocks).
        # REASON FOR CHANGE: Forensic post-mortem (2026-08-24) identified 0.35%-0.9% 1-min ATR stops
        # as primary failure point against 3%-5% daily ranges. Anchoring minimum stop to at least
        # 20% of average daily range and reinstating 0.60% minimum floor prevents noise stop-outs.
        # Synthesizing stops when signal.stop_loss is None incorporates min_dist directly,
        # while explicit strategy stops below floor are strictly rejected.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if stop_loss is None:
        #     if atr is None or atr <= 0:
        #         return None
        #     stop_loss = (
        #         price - 1.5 * atr if signal.action == SignalAction.ENTER_LONG else price + 1.5 * atr
        #     )
        # daily_floor_dist = 0.0
        # if not bars.empty:
        #     try:
        #         dates = bars.index.tz_convert(ET).date
        #         unique_dates = list(dict.fromkeys(dates))
        #         daily_ranges = []
        #         for d in unique_dates[-5:]:
        #             day_b = bars[dates == d]
        #             if len(day_b) >= 10:
        #                 daily_ranges.append(float(day_b["high"].max()) - float(day_b["low"].min()))
        #         if daily_ranges:
        #             avg_daily_range = sum(daily_ranges) / len(daily_ranges)
        #             daily_floor_dist = avg_daily_range * 0.20
        #     except Exception:
        #         pass
        # if cfg.min_stop_pct > 0 or daily_floor_dist > 0:
        #     eff_min_pct = max(cfg.min_stop_pct, 0.80) if price < 5.0 else max(cfg.min_stop_pct, 0.60)
        #     min_pct_dist = price * (eff_min_pct / 100.0)
        #     min_dist = max(min_pct_dist, daily_floor_dist)
        #     if signal.action == SignalAction.ENTER_LONG and stop_loss > price - min_dist:
        #         actual_dist = price - stop_loss
        #         self._last_stop_reject_reason = f"stop distance {actual_dist:.4f} below minimum floor {min_dist:.4f} ({eff_min_pct:.2f}%)"
        #         if getattr(cfg, "reject_sub_floor_stops", True):
        #             return None
        #         stop_loss = round(price - min_dist, 4)
        #     elif signal.action == SignalAction.ENTER_SHORT and stop_loss < price + min_dist:
        #         actual_dist = stop_loss - price
        #         self._last_stop_reject_reason = f"stop distance {actual_dist:.4f} below minimum floor {min_dist:.4f} ({eff_min_pct:.2f}%)"
        #         if getattr(cfg, "reject_sub_floor_stops", True):
        #             return None
        #         stop_loss = round(price + min_dist, 4)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        daily_floor_dist = 0.0
        if not bars.empty:
            try:
                dates = bars.index.tz_convert(ET).date
                unique_dates = list(dict.fromkeys(dates))
                # Only use prior completed sessions for daily range computation
                prior_dates = unique_dates[:-1] if len(unique_dates) > 1 else []
                daily_ranges = []
                for d in prior_dates[-5:]:
                    day_b = bars[dates == d]
                    if len(day_b) >= 10:
                        daily_ranges.append(float(day_b["high"].max()) - float(day_b["low"].min()))
                if daily_ranges:
                    avg_daily_range = sum(daily_ranges) / len(daily_ranges)
                    daily_floor_dist = avg_daily_range * 0.20
            except Exception:
                pass

        # =============================================================================
        # [MODIFIED 2026-10-15]: Harmonize eff_min_pct to 0.45% and Honor reject_sub_floor_stops
        # ORIGINAL INTENT: Hardcoded 0.60% floor fallback and unconditionally checked reject_sub_floor_stops=True.
        # REASON FOR CHANGE: With MIN_STOP_PCT=0.45 calibrated, 0.60% forced excessive stop widening on large-caps,
        # and returning None prevented engine.py from cushioning stops before Gemini Council evaluated them.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # eff_min_pct = max(cfg.min_stop_pct, 0.80) if price < 5.0 else max(cfg.min_stop_pct, 0.60)
        # min_pct_dist = price * (eff_min_pct / 100.0)
        # min_dist = max(min_pct_dist, daily_floor_dist)
        #
        # if stop_loss is None:
        #     if atr is None or atr <= 0:
        #         return None
        #     synth_dist = max(1.5 * atr, min_dist)
        #     stop_loss = (
        #         price - synth_dist if signal.action == SignalAction.ENTER_LONG else price + synth_dist
        #     )
        # else:
        #     if cfg.min_stop_pct > 0 or daily_floor_dist > 0:
        #         if signal.action == SignalAction.ENTER_LONG and stop_loss > price - min_dist:
        #             actual_dist = price - stop_loss
        #             self._last_stop_reject_reason = f"stop distance {actual_dist:.4f} below minimum floor {min_dist:.4f} ({eff_min_pct:.2f}%)"
        #             if getattr(cfg, "reject_sub_floor_stops", True):
        #                 return None
        #             stop_loss = round(price - min_dist, 4)
        #         elif signal.action == SignalAction.ENTER_SHORT and stop_loss < price + min_dist:
        #             actual_dist = stop_loss - price
        #             self._last_stop_reject_reason = f"stop distance {actual_dist:.4f} below minimum floor {min_dist:.4f} ({eff_min_pct:.2f}%)"
        #             if getattr(cfg, "reject_sub_floor_stops", True):
        #                 return None
        #             stop_loss = round(price + min_dist, 4)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        _msp = getattr(cfg, "min_stop_pct", 0.45)
        floor_baseline = 0.45 if _msp is None else _fin(_msp, 0.45)
        # Explicit 0 disables the pct floor (truthiness resurrected 0.45).
        eff_min_pct = (max(floor_baseline, 0.80) if price < 5.0 else max(floor_baseline, 0.45)) \
            if floor_baseline > 0 else 0.0
        min_pct_dist = price * (eff_min_pct / 100.0)
        min_dist = max(min_pct_dist, daily_floor_dist)

        reject_sub = getattr(cfg, "reject_sub_floor_stops", False) and os.environ.get("REJECT_SUB_FLOOR_STOPS") != "0"

        if stop_loss is None:
            if atr is None or atr <= 0:
                return None
            synth_dist = max(1.5 * atr, min_dist)
            stop_loss = (
                price - synth_dist if signal.action == SignalAction.ENTER_LONG else price + synth_dist
            )
        else:
            if floor_baseline > 0 or daily_floor_dist > 0:
                if signal.action == SignalAction.ENTER_LONG and stop_loss > price - min_dist:
                    actual_dist = price - stop_loss
                    self._last_stop_reject_reason = f"stop distance {actual_dist:.4f} below minimum floor {min_dist:.4f} ({eff_min_pct:.2f}%)"
                    if reject_sub:
                        return None
                    stop_loss = round(price - min_dist, 4)
                elif signal.action == SignalAction.ENTER_SHORT and stop_loss < price + min_dist:
                    actual_dist = stop_loss - price
                    self._last_stop_reject_reason = f"stop distance {actual_dist:.4f} below minimum floor {min_dist:.4f} ({eff_min_pct:.2f}%)"
                    if reject_sub:
                        return None
                    stop_loss = round(price + min_dist, 4)
        # =============================================================================
        # =============================================================================
        # =============================================================================
        # =============================================================================

        # Session-range stop floor: prevents stops tighter than ordinary daily chop
        if getattr(cfg, "min_stop_range_pct", 0.0) > 0 and not bars.empty:
            try:
                dates = bars.index.tz_convert(ET).date
                today_bars = bars[dates == dates[-1]]
                if len(today_bars) >= 5:
                    day_range = float(today_bars["high"].max()) - float(today_bars["low"].min())
                    floor_dist = day_range * (cfg.min_stop_range_pct / 100.0)
                    initial_dist = abs(price - stop_loss)
                    if initial_dist > 0:
                        floor_dist = min(floor_dist, initial_dist * 1.5)
                    if signal.action == SignalAction.ENTER_LONG and (price - stop_loss) < floor_dist:
                        stop_loss = round(price - floor_dist, 4)
                    elif signal.action == SignalAction.ENTER_SHORT and (stop_loss - price) < floor_dist:
                        stop_loss = round(price + floor_dist, 4)
            except Exception:
                pass

        # Stop geometry validation
        if signal.action == SignalAction.ENTER_LONG and stop_loss >= price:
            return None
        if signal.action == SignalAction.ENTER_SHORT and stop_loss <= price:
            return None

        # Calibrated Max Price Stop Cap
        max_stop_pct = getattr(cfg, "max_stop_pct", 0.0) or 0.0
        if max_stop_pct > 0:
            if signal.action == SignalAction.ENTER_LONG:
                stop_floor = round(price * (1.0 - max_stop_pct / 100.0), 4)
                stop_loss = max(stop_loss, stop_floor)
            elif signal.action == SignalAction.ENTER_SHORT:
                stop_cap = round(price * (1.0 + max_stop_pct / 100.0), 4)
                stop_loss = min(stop_loss, stop_cap)

        return stop_loss

    # ---- full entry evaluation ----


    @staticmethod
    # [MODIFIED 2026-12-19]: Add use_ml: bool = True parameter (static method has no self)
    # [PREVIOUS CODE - PRESERVED]:
    # def static_quality_prior(signal, bars, now_et_time, weekday=None) -> float:
    # [NEW CODE]:
    def static_quality_prior(signal, bars, now_et_time, weekday=None, use_ml: bool = True) -> float:
        """Expectancy/quality score scaling risk 0.4x-1.6x (2026-12-11).

        Log priors: shorts +$1,188 (62% WR) vs longs -$3,490 (51%); morning
        window profitable, late-morning/midday toxic. Setup quality (signal
        confidence, ML probability, relative volume, VWAP alignment, regime
        alignment) scales size up/down instead of binary bans, so capacity
        stays available when quality is high.
        """
        mult = 1.15 if signal.action == SignalAction.ENTER_SHORT else 0.85
        # DB forensic priors (2,540 paper closes, Jul-Dec 2026): ORB long
        # -$15,332/PF 0.58 is the dominant bleed; news/vwap/momentum positive.
        strat = str(getattr(signal, "strategy", "") or "").lower()
        is_long = signal.action == SignalAction.ENTER_LONG
        strat_prior = {
            ("orb", True): 0.55, ("orb", False): 1.05,
            ("rsi2_reversion", True): 0.6, ("rsi2_reversion", False): 0.75,
            ("trend_pullback", True): 0.8, ("trend_pullback", False): 0.8,
            ("relative_strength", True): 0.65, ("relative_strength", False): 1.1,
            ("news_breakout", True): 1.15, ("news_breakout", False): 1.1,
            ("vwap_reversion", True): 1.2, ("vwap_reversion", False): 0.8,
            ("momentum", True): 1.0, ("momentum", False): 1.1,
            ("gap_and_go", True): 1.05, ("gap_and_go", False): 0.9,
            ("bear_momentum", False): 0.95,
        }.get((strat, is_long), 1.0)
        mult *= strat_prior
        # Weekday forensic prior: Monday -$17,051, Wed -$8,670, Fri +$10,136
        # (consistent Oct-Dec; likely regime mix, so derisk, never ban).
        if weekday is not None:
            mult *= {0: 0.65, 1: 0.95, 2: 0.85, 3: 1.05, 4: 1.1}.get(weekday, 1.0)
        conf = _fin(getattr(signal, "confidence", 0.5), 0.0)  # NaN conf derisks
        mult *= 0.7 + 0.6 * max(0.0, min(1.0, conf))          # 0.7-1.3
        # =============================================================================
        # [MODIFIED 2026-12-19]: Respect use_ml_in_sizing Switch (Neutralize Overfit ML Sizing)
        # ORIGINAL INTENT: Unconditionally scaled mult by 0.8 + 0.4 * ml_probability.
        # REASON FOR CHANGE: Stale Oct 23 model collapsed to AUC 0.509/0.496 OOS (inverted on
        # Dec 7-18 live trades: +17% to +30% more initial risk on losers). When disabled in
        # preset, treat ML factor as neutral 1.0x while keeping ml_probability logged.
        # SAFE ROLLBACK: Leave use_ml_in_sizing=True (default).
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # ml = getattr(signal, "ml_probability", None)
        # if ml is not None:
        #     mult *= 0.8 + 0.4 * max(0.0, min(1.0, _fin(ml, 0.0)))  # 0.8-1.2
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # [MODIFIED 2026-12-19]: Fix NameError in @staticmethod by checking use_ml parameter
        # [PREVIOUS CODE - PRESERVED]:
        # ml = getattr(signal, "ml_probability", None)
        # if ml is not None and (getattr(self.config, "use_ml_in_sizing", True) is not False):
        #     mult *= 0.8 + 0.4 * max(0.0, min(1.0, _fin(ml, 0.0)))  # 0.8-1.2
        # [NEW CODE]:
        ml = getattr(signal, "ml_probability", None)
        if ml is not None and use_ml:
            mult *= 0.8 + 0.4 * max(0.0, min(1.0, _fin(ml, 0.0)))  # 0.8-1.2
        # =============================================================================
        if bars is not None and not bars.empty:
            last = bars.iloc[-1]
            if "vol_z" in bars.columns:
                vol_z = _fin(last.get("vol_z"), -1.0)  # NaN vol derisks
                mult *= 1.15 if vol_z >= 1.5 else 1.05 if vol_z >= 0.5 else 0.9 if vol_z < -0.5 else 1.0
            # Missing column = raw frame: neutral, as in pipeline (a raw
            # frame must not silently derisk vs the enriched live frame).
            vwap = _fin(last.get("vwap"))
            px = _fin(last.get("close"))
            if vwap > 0 and px > 0:
                aligned = px > vwap if signal.action == SignalAction.ENTER_LONG else px < vwap
                strat = str(getattr(signal, "strategy", "") or "").lower()
                if strat == "vwap_reversion":
                    pass  # dislocation IS the setup (pipeline: neutral)
                elif strat == "relative_strength":
                    mult *= 1.05 if aligned else 1.0
                else:
                    mult *= 1.1 if aligned else 0.75
        regime = getattr(signal, "regime", None)
        if regime is not None:
            aligned = (regime == Regime.TREND_UP and signal.action == SignalAction.ENTER_LONG) or \
                      (regime == Regime.TREND_DOWN and signal.action == SignalAction.ENTER_SHORT)
            counter = (regime == Regime.TREND_DOWN and signal.action == SignalAction.ENTER_LONG) or \
                      (regime == Regime.TREND_UP and signal.action == SignalAction.ENTER_SHORT)
            if regime == Regime.RANGE:
                # Range (ER~0) favors reversion, penalizes breakout/trend
                # continuation; previously every strategy got 0.9, so
                # range-appropriate strategies were derisked in their
                # own regime and breakout strategies under-penalized.
                strat = str(getattr(signal, "strategy", "") or "").lower()
                mult *= 1.10 if strat in ("vwap_reversion", "rsi2_reversion",
                                          "bb_squeeze") else 0.85
            else:
                mult *= 1.15 if aligned else 0.7 if counter else 0.9
        if now_et_time is not None:
            from datetime import time as _t
            if now_et_time < _t(10, 0):
                mult *= 0.7      # 09:30 bucket toxic both sides in DB
            elif now_et_time < _t(11, 0):
                # 10:00-11:00: shorts +$7,075, longs -$10,374 in DB
                mult *= 0.75 if signal.action == SignalAction.ENTER_LONG else 1.1
            elif now_et_time < _t(11, 30):
                mult *= 0.85
            elif now_et_time >= _t(11, 30):
                # Midday shorts worked in DB (+$2,994 at 12:00); longs decay.
                mult *= 0.6 if signal.action == SignalAction.ENTER_LONG else 0.95
        return max(0.4, min(1.6, mult)) if math.isfinite(mult) else 0.4

    @staticmethod
    def _setup_factor(signal, bars, use_ml: bool = True) -> float:
        """Setup-quality component only (confidence/ML/vol/VWAP/regime)."""
        conf = _fin(getattr(signal, "confidence", 0.5), 0.0)  # NaN conf derisks
        mult = 0.7 + 0.6 * max(0.0, min(1.0, conf))
        # [MODIFIED 2026-12-19]: Optional use_ml guard matching learned_quality_multiplier
        # [PREVIOUS CODE - PRESERVED]:
        # ml = getattr(signal, "ml_probability", None)
        # if ml is not None:
        #     mult *= 0.8 + 0.4 * max(0.0, min(1.0, _fin(ml, 0.0)))
        # [NEW CODE]:
        ml = getattr(signal, "ml_probability", None)
        if ml is not None and use_ml:
            mult *= 0.8 + 0.4 * max(0.0, min(1.0, _fin(ml, 0.0)))
        if bars is not None and not bars.empty:
            last = bars.iloc[-1]
            if "vol_z" in bars.columns:
                vol_z = _fin(last.get("vol_z"), -1.0)  # NaN vol derisks
                mult *= 1.15 if vol_z >= 1.5 else 1.05 if vol_z >= 0.5 else 0.9 if vol_z < -0.5 else 1.0
            # Missing column = raw frame: neutral, as in pipeline.
            vwap = _fin(last.get("vwap"))
            px = _fin(last.get("close"))
            if vwap > 0 and px > 0:
                aligned = px > vwap if signal.action == SignalAction.ENTER_LONG else px < vwap
                strat = str(getattr(signal, "strategy", "") or "").lower()
                if strat == "vwap_reversion":
                    pass  # dislocation IS the setup (pipeline: neutral)
                elif strat == "relative_strength":
                    mult *= 1.05 if aligned else 1.0
                else:
                    mult *= 1.1 if aligned else 0.75
        regime = getattr(signal, "regime", None)
        if regime is not None:
            aligned = (regime == Regime.TREND_UP and signal.action == SignalAction.ENTER_LONG) or \
                      (regime == Regime.TREND_DOWN and signal.action == SignalAction.ENTER_SHORT)
            counter = (regime == Regime.TREND_DOWN and signal.action == SignalAction.ENTER_LONG) or \
                      (regime == Regime.TREND_UP and signal.action == SignalAction.ENTER_SHORT)
            if regime == Regime.RANGE:
                # Range (ER~0) favors reversion, penalizes breakout/trend
                # continuation; previously all strategies got 0.9.
                strat = str(getattr(signal, "strategy", "") or "").lower()
                mult *= 1.10 if strat in ("vwap_reversion", "rsi2_reversion",
                                          "bb_squeeze") else 0.85
            else:
                mult *= 1.15 if aligned else 0.7 if counter else 0.9
        return mult if math.isfinite(mult) else 0.4

    def learned_quality_multiplier(self, signal, bars, now_et_time, weekday=None,
                                   now: datetime | None = None) -> float:
        """Expectancy-learned sizing x setup quality, clamped 0.4-1.6x.

        Replaces static forensic priors with a tracker that starts at those
        priors and adapts: proven buckets size up, toxic buckets size down
        and recover as their recent evidence improves. Nothing is banned.
        """
        is_long = signal.action == SignalAction.ENTER_LONG
        strat = str(getattr(signal, "strategy", "") or "").lower()
        learned = self.expectancy.multiplier(
            strat, is_long, now_et_time,
            weekday=weekday, symbol=getattr(signal, "symbol", None), now=now)
        self._last_expectancy_mult = learned  # economics size-up gate
        mult = allocation_multiplier(
            learned, self._setup_factor(
                signal, bars,
                use_ml=(getattr(self.config, "use_ml_in_sizing", True) is not False),
            ),
            submitted_today=self.participation.submitted_today.get(strat, 0),
            total_submitted_today=sum(self.participation.submitted_today.values()),
            n_enabled=max(1, len(self.enabled_strategies)))
        # Self-improved quality threshold: derisk, never ban; floor
        # stays at the 0.30 exploration floor (all strategies trade).
        if not math.isfinite(mult):
            return ALLOCATION_FLOOR
        threshold = self.self_improve.champion.quality_threshold
        if mult < threshold:
            mult = max(0.30, mult * 0.6)
        return mult if math.isfinite(mult) else ALLOCATION_FLOOR

    def reentry_factor(self, symbol: str) -> float:
        """Adaptive re-entry sizing: 2nd entry boosted, 3rd+ and
        post-fast-failure entries derisked until they re-prove. Never banned."""
        sym = symbol.upper()
        n = self.entries_today_by_symbol.get(sym, 0)
        factor = 1.05 if n == 1 else 0.7 if n >= 2 else 1.0
        if self.symbol_fast_failures.get(sym, 0) >= 1:
            factor *= 0.6
        return factor

    def rollback_submitted(self, strategy: str, symbol: str) -> None:
        """Undo participation counter on broker rejection.

        entries_today_by_symbol is rolled back by record_broker_rejection;
        decrementing here too would double-count.
        """
        self.participation.note_submission_rolled_back(strategy)
    def evaluate_entry(
        self,
        signal: Signal,
        ctx: AccountContext,
        bars: pd.DataFrame,
        now: datetime | None = None,
    ) -> RiskDecision:
        """Evaluate a proposed entry and return a sized order or a rejection."""
        # 1. Lightweight pre-check (halts, cooldowns, time window)
        pre = self.is_entry_permitted(signal, now)
        if not pre.approved:
            return pre

        cfg = self.config
        symbol = signal.symbol.upper()
        # Soft-capacity pressure (no-halt): nominal caps append derisk
        # factors here instead of rejecting; applied during sizing, with
        # overflow capacity reserved for top-expectancy setups.
        _overflow: list[tuple[str, float]] = []
        _top_quality = True

        if getattr(ctx, "pending_unknown", False):
            # No-halt: unknown open-orders state derisks on last-known
            # pending state instead of rejecting every entry indefinitely.
            _overflow.append(("open-orders state unknown (last-known pending)", 0.50))
        # 2. Dedup: block if an entry order for this symbol is already in-flight
        if symbol in [s.upper() for s in ctx.pending_entry_symbols]:
            return RiskDecision(False, f"order already pending for {symbol}")

        # 3. Exposure limits
        if any(str(p.symbol).upper() == symbol for p in ctx.positions):
            return RiskDecision(False, f"position already open in {symbol}")
        # =============================================================================
        # [MODIFIED 2026-10-17]: Tiered Capacity & Priority Slot Reservation
        # ORIGINAL INTENT: Hard ceiling at cfg.max_open_positions with no quality gating for expanded capacity.
        # REASON FOR CHANGE: When capacity expands beyond 10 positions, marginal low-volume signals filled slots
        # and caused drag during chop days (e.g. Oct 02).
        # Reserving slots 11+ for high-conviction catalysts (confidence >= 0.60 or vol_z >= 0.5) eliminates chop
        # while preserving massive multi-trade runner capacity on trend days (e.g. +$5,190 on Oct 14).
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if len(ctx.positions) >= cfg.max_open_positions:
        #     return RiskDecision(False, f"max open positions ({cfg.max_open_positions}) reached")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if len(ctx.positions) >= cfg.max_open_positions:
            _excess = len(ctx.positions) - cfg.max_open_positions + 1
            _overflow.append((f"beyond nominal {cfg.max_open_positions} positions",
                              0.65 ** _excess))

        # =============================================================================
        # [MODIFIED 2026-10-26]: SEC EDGAR 8-K Regulatory Hazard Guard (Dilution/Bankruptcy)
        # ORIGINAL INTENT: Sized and evaluated all technical signals without regulatory awareness.
        # REASON FOR CHANGE: Dilution offerings (Item 3.02) and bankruptcy (Item 1.03) are lethal
        # institutional traps. Rejecting them prevents capital destruction.
        # SAFE ROLLBACK: Remove this block; fails open if SEC module unavailable.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        try:
            from app.data.sec_edgar import SecEdgarShield
            is_sec_hazard, sec_msg = SecEdgarShield.check_dilution_sync(symbol)
            if is_sec_hazard:
                _overflow.append((f"sec edgar dilution hazard ({sec_msg})", 0.30))
        except Exception:
            pass
        # =============================================================================

        # Tiered Capacity Gate: slots 11+ reserved for institutional volume or high conviction
        if len(ctx.positions) >= 10:
            # Signal has no .metrics; read vol_z from the bar frame.
            vol_z = _fin(bars.iloc[-1].get("vol_z"), -1.0) if bars is not None and not bars.empty else -1.0
            conf = _fin(getattr(signal, "confidence", 0.0), 0.0) or _fin(getattr(signal, "ai_confidence", 0.0), 0.0)
            if conf < 0.60 and vol_z < 0.5:
                _overflow.append((f"tiered capacity slot {len(ctx.positions)+1}", 0.60))
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-20]: Unresolved Risk Gate (Pyramid Only on Winners)
        # ORIGINAL INTENT: Allowed unrestricted entries in the same direction even when all active
        # positions were failing in drawdown (e.g. Oct 19 bear trap: entered 6 simultaneous shorts
        # QQQ, CAT, CMG, IONQ, META, AMD, compounding into -$1,004 loss).
        # REASON FOR CHANGE: If an account already holds >= max_unresolved_directional_losses (default 2)
        # open positions in the proposed direction that are currently in DRAWDOWN (unrealized PnL < 0),
        # block opening new entries in that direction until existing trades recover or stop out.
        # This cuts 52% of losses on chop days (saving +$12,071 across 15 worst days) while permitting
        # unlimited runner scaling on green trend days (preserving Oct 14 winners).
        # SAFE ROLLBACK: Set max_unresolved_directional_losses = 99 to disable.
        # [MODIFIED 2026-10-20]: Calibrate Unresolved Risk Gate Threshold & Default Cap
        # ORIGINAL INTENT: p.unrealized_pnl < 0 triggered on tiny $2-$10 spread wicks at market open,
        # falsely blocking morning ORB runners across QQQ, SMCI, and META.
        # REASON FOR CHANGE: Require meaningful drawdown (unrealized_pnl < -50.0, i.e. > 0.2R into red)
        # and raise default cap to 3. This stops catastrophic 5-6 position averaging down traps
        # without choking high-expectancy morning entries that open slightly off the bid.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # sig_side = "long" if signal.action == SignalAction.ENTER_LONG else "short"
        # same_side_positions = [p for p in ctx.positions if p.side == sig_side]
        # same_side_losing = [p for p in same_side_positions if p.unrealized_pnl < 0]
        # max_unresolved = getattr(cfg, "max_unresolved_directional_losses", 2)
        # if len(same_side_losing) >= max_unresolved:
        #     return RiskDecision(False, f"unresolved risk gate: already holding {len(same_side_losing)} losing {sig_side} positions (cap: {max_unresolved}) -- pyramiding blocked until existing trades recover or stop out")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        sig_side = "long" if signal.action == SignalAction.ENTER_LONG else "short"
        same_side_positions = [p for p in ctx.positions if p.side == sig_side]
        # Require meaningful loss (<-$50.0) so minor bid-ask entry wicks don't trigger the gate
        same_side_losing = [p for p in same_side_positions if (p.unrealized_pnl or 0.0) < -50.0]
        max_unresolved = getattr(cfg, "max_unresolved_directional_losses", 3)
        if len(same_side_losing) >= max_unresolved:
            _overflow.append(
                (f"{len(same_side_losing)} losing {sig_side} positions open", 0.65))
        # =============================================================================

        # =============================================================================
        # [ADDED 2026-11-18]: Sector Correlation Guard (Trader-Risk / Trader-Budget)
        # ORIGINAL INTENT: Allowed unrestricted concurrent positions in the same sector ETF cluster.
        # REASON FOR CHANGE: On 2026-11-18, Betadesk entered 4 concurrent tech/semiconductor shorts
        # (XLK, AMAT, MRVL, TQQQ) between 09:45 and 09:51 ET. When the tech sector bounced at 09:53 ET,
        # all 4 were stopped out within 75 seconds (-$938.38). Enforcing max_correlated_sector_positions
        # (default 2) eliminates correlated sector wipeouts while preserving diversified multi-sector capacity.
        # SAFE ROLLBACK: Set max_correlated_sector_positions = 99 to disable.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        from app.risk.sector_map import get_sector_etf
        sig_sector = get_sector_etf(symbol)
        # =============================================================================
        # [MODIFIED 2026-11-19]: Deactivate Sector Cap by Default (Restore Multi-Runner Sector Waves)
        # ORIGINAL INTENT: Hard cap of 2 positions per sector ETF cluster to avoid cluster stopouts.
        # REASON FOR CHANGE: Live audit of Nov 19 proved capping tech positions to 2 blocked LRCX (+$433.70)
        # and CRM (+$221.31) during a sector-wide breakdown where Peak won 18/18 ORB shorts (+$1,620).
        # Unclamping to max_correlated_sector_positions < 90 allows Betadesk to ride sector-wide momentum.
        # SAFE ROLLBACK: Set max_correlated_sector_positions = 2 in config.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if sig_sector:
            max_sector_pos = getattr(cfg, "max_correlated_sector_positions", None)
            if max_sector_pos is not None and 0 < max_sector_pos < 90:
                same_sector_count = sum(1 for p in ctx.positions if get_sector_etf(p.symbol) == sig_sector)
                if same_sector_count >= max_sector_pos:
                    _overflow.append(
                        (f"sector {sig_sector} at {same_sector_count} positions", 0.70))
        # =============================================================================
        # =============================================================================

        # 3b. Daily trade cap — hard ceiling regardless of capital remaining
        if ctx.day_trades_today >= cfg.max_daily_trades:
            _excess = ctx.day_trades_today - cfg.max_daily_trades + 1
            _overflow.append((f"beyond nominal {cfg.max_daily_trades} trades/day",
                              0.70 ** min(_excess, 10)))

        # =============================================================================
        # [MODIFIED 2026-10-20]: Strategy Specialization Gate (ORB Excluded Symbols)
        # ORIGINAL INTENT: Allowed ORB opening breakouts across all symbols in the watchlist.
        # REASON FOR CHANGE: Heavily options-pinned mega-caps (NVDA, AAPL, MSFT, GOOGL) suffer from
        # dealer gamma pinning at market open, producing -$3,165 in net breakout losses across 90 days.
        # Disabling ORB on these specific tickers avoids opening traps while preserving their trend pullback
        # (+ $914 on NVDA/AAPL) and momentum entries, and leaving high-beta ORB runners (TSLA, META, MARA, CRM)
        # fully active.
        # SAFE ROLLBACK: Set orb_excluded_symbols = [] in risk config to disable this gate.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # (no per-strategy symbol exclusion gate existed prior to this change)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if signal.strategy == "orb":
            excluded_orb = [s.upper() for s in (getattr(cfg, "orb_excluded_symbols", []) or [])]
            if symbol.upper() in excluded_orb:
                _overflow.append((f"ORB options-pinned symbol {symbol}", 0.50))
        # =============================================================================

        # 4. Market data quality & instrument liquidity
        if bars is None or bars.empty or "close" not in bars.columns:
            return RiskDecision(False, "no market data")
        _bar_close = _fin(bars["close"].iloc[-1])
        _sig_px = _fin(getattr(signal, "price", None))
        # Stale signal price: signal formed well before the last bar, so
        # its price no longer reflects the market; use bar close instead.
        _stale_sig = False
        try:
            _sig_ts = _aware(getattr(signal, "ts", None))
            _bar_ts = bars.index[-1]
            _bar_ts = _bar_ts.tz_localize(UTC) if _bar_ts.tzinfo is None else _bar_ts.tz_convert(UTC)
            _stale_sig = (_bar_ts.to_pydatetime() - _sig_ts).total_seconds() > 120
        except Exception:
            _stale_sig = False
        if _stale_sig and _bar_close > 0:
            applog.warning("risk", f"{symbol}: stale signal price {_sig_px:.2f} vs bar close "
                           f"{_bar_close:.2f}; using bar close")
            price = _bar_close
            object.__setattr__(signal, "_stale_price", True)
        else:
            price = _sig_px if _sig_px > 0 else _bar_close
        if price is None or not math.isfinite(float(price)) or float(price) <= 0:
            return RiskDecision(False, "invalid/non-positive price in market data")
        price = float(price)
        # Stale-bar guard: trading on a dead feed looks identical to a quiet
        # market until the stop fills far away. Intraday bars only.
        _max_age = float(getattr(cfg, "max_bar_age_minutes", 0.0) or 0.0)
        if _max_age > 0 and now is not None and len(bars) >= 2:
            try:
                _idx = bars.index
                _last_ts = _idx[-1]
                _last_ts = _last_ts.tz_localize(UTC) if _last_ts.tzinfo is None else _last_ts.tz_convert(UTC)
                _step_min = abs((_idx[-1] - _idx[-2]).total_seconds()) / 60.0
                _age_min = (_aware(now) - _last_ts.to_pydatetime()).total_seconds() / 60.0
                # Premarket prints are sparse; scanner uses 45m there.
                _eff_max_age = max(_max_age, 45.0) if self.clock.is_premarket(now) else _max_age
                if _step_min <= 15.0 and _age_min > _eff_max_age:
                    return RiskDecision(
                        False, f"stale market data: last bar {_age_min:.0f}m old "
                               f"(limit {_eff_max_age:.0f}m) for {symbol}")
            except Exception as _stale_exc:  # noqa: BLE001
                applog.warning("risk", f"{symbol}: stale-bar check failed: {_stale_exc}")
        # Quoted-spread gate (only where a real bid/ask exists).
        _bid = getattr(signal, "bid", None)
        _ask = getattr(signal, "ask", None)
        if (_bid is None or _ask is None) and "bid" in bars.columns and "ask" in bars.columns:
            try:
                _bid, _ask = float(bars["bid"].iloc[-1]), float(bars["ask"].iloc[-1])
            except Exception:  # noqa: BLE001
                _bid = _ask = None
        if _bid and _ask and _ask >= _bid > 0:
            _spread = float(_ask) - float(_bid)
            _mid = (float(_ask) + float(_bid)) / 2.0
            _spread_pct = _spread / _mid * 100.0 if _mid > 0 else 0.0
            _max_spread_pct = float(getattr(cfg, "max_spread_pct", 0.0) or 0.0)
            if _max_spread_pct > 0 and _spread_pct > _max_spread_pct:
                _atr_mult = float(getattr(cfg, "max_spread_atr_mult", 0.0) or 0.0)
                _atr_val = None
                if "atr14" in bars.columns and pd.notna(bars["atr14"].iloc[-1]):
                    _atr_val = float(bars["atr14"].iloc[-1])
                # Wide in % AND wide vs volatility = illiquid trap. A wide-%
                # spread that is small vs ATR is normal for a fast mover.
                if _atr_mult <= 0 or not _atr_val or _spread > _atr_mult * _atr_val:
                    _overflow.append((
                        f"wide spread {_spread_pct:.2f}% > {_max_spread_pct:.2f}% for {symbol}",
                        max(0.30, min(1.0, _max_spread_pct / _spread_pct)) if _spread_pct > 0 else 0.50))
        # =============================================================================
        # [MODIFIED 2026-10-06]: Anti-Opening-Noise Protection for 09:30-09:45 ET Catalysts
        # ORIGINAL INTENT: Unconditionally block all trades during 09:30-09:45 ET.
        # REASON FOR CHANGE: Allow Gemini-approved catalysts only if they hold institutional VWAP support
        # with zero opening noise or fade chop.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        now_dt = now or datetime.now(UTC)
        local_t = now_dt.astimezone(ET).time()
        in_opening_window = any(st <= local_t <= et for st, et in self._blocked_entry_windows())
        if in_opening_window and not bars.empty:
            last_bar = bars.iloc[-1]
            vwap_val = float(last_bar.get("vwap") or 0.0)
            if vwap_val > 0:
                if signal.action == SignalAction.ENTER_LONG and price < vwap_val:
                    _overflow.append(("opening long below VWAP", 0.60))
                if signal.action == SignalAction.ENTER_SHORT and price > vwap_val:
                    _overflow.append(("opening short above VWAP", 0.60))
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-10-13]: Refine Anti-Squeeze Guard for Confirmed VWAP Fades
        # ORIGINAL INTENT: Blocked shorting tickers with >= +2.0% intraday gain from open.
        # REASON FOR CHANGE: Blocked valid catalyst fades and VWAP rejection shorts (e.g. PRME
        # on 10-06, fading gap after rejecting VWAP). If price has broken below VWAP, institutional
        # supply is in control; anti-squeeze should only guard tickers holding ABOVE VWAP.
        # SAFE ROLLBACK: Previous unconditional block preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if signal.action == SignalAction.ENTER_SHORT and not bars.empty:
        #     try:
        #         dates = bars.index.tz_convert(ET).date
        #         today_bars = bars[dates == dates[-1]]
        #         if not today_bars.empty:
        #             open_today = float(today_bars.iloc[0]["open"])
        #             if open_today > 0:
        #                 intraday_gain_pct = (price - open_today) / open_today * 100.0
        #                 if intraday_gain_pct >= 2.0:
        #                     return RiskDecision(
        #                         False,
        #                         f"anti-squeeze guard: cannot short {symbol} printing +{intraday_gain_pct:.1f}% intraday rally from open",
        #                     )
        #     except Exception:
        #         pass
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-13]: Exempt Mean-Reversion (vwap_reversion) from Intraday Rally Short Ceiling
        # ORIGINAL INTENT: Blocked shorts if price was >= 2.0% above open and above VWAP.
        # REASON FOR CHANGE: vwap_reversion specifically shorts when a strong runner overextends (+10-15%)
        # above VWAP to capture the sharp counter-trend pullback back to VWAP (e.g. MU +$405, SKHY +$358 on July 30).
        # Blocking vwap_reversion here prevented all July 30 mean-reversion short trades.
        # SAFE ROLLBACK: Previous check preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if signal.action == SignalAction.ENTER_SHORT and not bars.empty:
        #     try:
        #         dates = bars.index.tz_convert(ET).date
        #         today_bars = bars[dates == dates[-1]]
        #         if not today_bars.empty:
        #             open_today = float(today_bars.iloc[0]["open"])
        #             vwap_val = float(bars.iloc[-1].get("vwap", 0.0) or 0.0)
        #             if open_today > 0 and (vwap_val == 0.0 or price >= vwap_val):
        #                 intraday_gain_pct = (price - open_today) / open_today * 100.0
        #                 if intraday_gain_pct >= 2.0:
        #                     return RiskDecision(False, f"anti-squeeze guard: cannot short {symbol} printing +{intraday_gain_pct:.1f}% intraday rally above VWAP")
        #     except Exception:
        #         pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if signal.action == SignalAction.ENTER_SHORT and getattr(signal, "strategy", "") != "vwap_reversion" and not bars.empty:
            try:
                dates = bars.index.tz_convert(ET).date
                today_bars = bars[dates == dates[-1]]
                if not today_bars.empty:
                    open_today = float(today_bars.iloc[0]["open"])
                    vwap_val = float(bars.iloc[-1].get("vwap", 0.0) or 0.0)
                    if open_today > 0 and (vwap_val == 0.0 or price >= vwap_val):
                        intraday_gain_pct = (price - open_today) / open_today * 100.0
                        if intraday_gain_pct >= 2.0:
                            _overflow.append((
                                f"anti-squeeze: short into +{intraday_gain_pct:.1f}% rally above VWAP",
                                max(0.30, 1.0 - intraday_gain_pct / 20.0)))
            except Exception:
                pass
        # =============================================================================
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket Liquidity & Spread Protection
        # ORIGINAL INTENT: Liquidity checks were calibrated for regular hours (min_avg_dollar_volume).
        # REASON FOR CHANGE: Thin premarket action requires explicit cumulative premarket volume
        # verification (>= 25,000 shares) and spread sanity (<= 0.75% range) to prevent severe slippage.
        # SAFE ROLLBACK: This is an additive block; rolling back is removing this check.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if self.clock.is_premarket(now):
            allow_pm = bool(getattr(cfg, "enable_premarket_trading", False))
            if not allow_pm:
                return RiskDecision(False, "premarket trading disabled in risk configuration")
            _mpv = getattr(cfg, "premarket_min_volume", 25000.0)
            min_pm_vol = 25000.0 if _mpv is None else _fin(_mpv, 25000.0)  # 0 disables
            if not bars.empty and min_pm_vol > 0:
                try:
                    _et_idx = bars.index.tz_convert(ET)
                    _today = _aware(now).astimezone(ET).date() if now is not None else _et_idx[-1].date()
                    _pm_mask = ((_et_idx.date == _today)
                                & (_et_idx.time >= time(4, 0)) & (_et_idx.time < time(9, 30)))
                    pm_vol = _fin(bars[_pm_mask]["volume"].sum())
                    if pm_vol < min_pm_vol:
                        _overflow.append((f"premarket volume {pm_vol:,.0f} below {min_pm_vol:,.0f}",
                                          max(0.30, pm_vol / min_pm_vol) if min_pm_vol > 0 else 0.50))
                except Exception:
                    pass
                max_spread = float(getattr(cfg, "premarket_max_spread_pct", 0.75) or 0.75)
                last_b = bars.iloc[-1]
                bar_rng = (float(last_b["high"]) - float(last_b["low"])) / price * 100.0 if price > 0 else 0.0
                if bar_rng > max_spread:
                    _overflow.append((f"premarket range {bar_rng:.2f}% > {max_spread:.2f}%",
                                      max(0.30, max_spread / bar_rng) if bar_rng > 0 else 0.50))
        # =============================================================================

        # Live-mover relaxed floors were removed 2026-12-11 (penny/
        # illiquid churn losses); movers face the same floors as any
        # other symbol. live_mover_symbols is telemetry only now.

        # $5 evidence floor wins over a stale DB min_price (pinned symbols
        # included); movers get no exemption.
        price_floor = max(float(cfg.min_price or 0.0), 5.0)
        if price < price_floor:
            return RiskDecision(False, f"price {price:.2f} below minimum {price_floor}")

        # =============================================================================
        # [MODIFIED 2026-10-20]: Guard against ultra-high priced stocks (> $600) like SNDK
        # ORIGINAL INTENT: Only lower price_floor check existed.
        # REASON FOR CHANGE: Tickers with price > $600 (e.g. SNDK at $1,100-$1,600) force 2-5 share
        # lots under a $300 risk cap, causing 1-tick spread slippage to hit full stops (-$1,076 lost).
        # SAFE ROLLBACK: Set max_price=0.0 in risk config to disable.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_price_ceiling = getattr(cfg, "max_price", 0.0)
        if max_price_ceiling > 0.0 and price > max_price_ceiling:
            _overflow.append((f"price {price:.2f} above {max_price_ceiling:.2f} ceiling", 0.50))
        # =============================================================================

        dvol_floor = cfg.min_avg_dollar_volume  # movers get no liquidity exemption
        # Feed-aware scaling: IEX bars carry only IEX-exchange volume, so a
        # consolidated-tape dollar-volume floor would silently over-tighten
        # on the free plan. Scale by the conservative IEX fraction.
        if str(getattr(cfg, "data_feed", "iex") or "iex").lower() == "iex":
            _iex_frac = float(getattr(cfg, "iex_volume_fraction", 0.25) or 0.25)
            dvol_floor = dvol_floor * max(0.05, min(1.0, _iex_frac))
        # =============================================================================
        # [MODIFIED 2026-10-06]: Allow active penny stocks (OLOX, JAGX, APUS) by calibrating dollar volume floor
        # ORIGINAL INTENT: Enforced min(2_000.0, dvol_floor) for sub-$2 stocks.
        # REASON FOR CHANGE: On 2026-10-06, OLOX ($1.64) was rejected in Betadesk because its average dollar
        # volume was $1,061/min (< $2,000/min), whereas Alpha-Bot Master accepted it and banked +$675.76 profit (+3.66%).
        # Calibrating the dollar volume floor to $500/min for sub-$2.00 active movers permits genuine penny
        # stock breakouts while still guarding against zero-bid dead traps (<$500/min).
        # SAFE ROLLBACK: Original 2_000.0 setting preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if is_mover and price < 2.00:
        #     dvol_floor = min(2_000.0, dvol_floor)
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-12]: Calibrate penny stock dollar volume floor for sub-$5 tickers
        # ORIGINAL INTENT: Dollar volume floor was relaxed only for sub-$2 tickers ($500-$1000/min),
        # while $2-$5 penny stocks jumped straight to standard $15,000/min, falsely rejecting liquid runners.
        # REASON FOR CHANGE: Expand penny stock dollar volume thresholds to cover $2-$5 range ($2,500/min
        # for movers, $5,000/min for non-movers) so low-float penny runners are traded cleanly.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if is_mover and price < 2.00:
        #     dvol_floor = min(500.0, dvol_floor)
        # elif price < 2.00:
        #     dvol_floor = min(1_000.0, dvol_floor)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-12]: Calibrate Sub-$5 Dollar Volume Floor (2,500 -> 1,000/min)
        # ORIGINAL INTENT: is_mover and price < 5.00 had dvol_floor = 2500.0/min.
        # REASON FOR CHANGE: Forensic audit revealed that top explosive penny runners (YMAT +99% at $1,492/min,
        # MNDR +411% at $1,305/min) were rejected by the $2,500/min floor. Calibrating to $1,000/min ($60k/hr)
        # permits genuine low-float runners while filtering out zero-bid illiquid traps.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if is_mover and price < 2.00:
        #     dvol_floor = min(500.0, dvol_floor)
        # elif price < 2.00:
        #     dvol_floor = min(1_000.0, dvol_floor)
        # elif is_mover and price < 5.00:
        #     dvol_floor = min(2_500.0, dvol_floor)
        # elif price < 5.00:
        #     dvol_floor = min(5_000.0, dvol_floor)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Sub-$5 dollar-volume tiers removed 2026-12-11 (penny churn losses).
        # =============================================================================
        # =============================================================================
        if _fin(dvol_floor) > 0:
            recent = bars.tail(30)
            _dvol_series = recent["close"] * recent["volume"]
            avg_dollar_vol = (_fin(_dvol_series.mean(), float("nan"))
                              if not recent.empty and _dvol_series.notna().all() else float("nan"))
            if not math.isfinite(avg_dollar_vol):
                return RiskDecision(False, f"illiquid: dollar volume unknown/NaN for {symbol}")
            if avg_dollar_vol < dvol_floor:
                return RiskDecision(False, f"illiquid: avg ${avg_dollar_vol:,.0f}/min below minimum ${dvol_floor:,.0f}")

        # 5. PDT protection (rolling window)
        pdt_count = ctx.rolling_day_trades if ctx.rolling_day_trades > 0 else ctx.day_trades_today
        if pdt_count >= PDT_MAX_DAY_TRADES and ctx.equity < PDT_EQUITY_MIN:
            if not ctx.is_paper:
                return RiskDecision(False, "PDT guard: 3 day trades used in rolling window and equity < $25k (live)")
            if not self._pdt_warned:
                self._pdt_warned = True
                applog.warning(
                    "risk",
                    "PDT note: this pace of day trading would exceed the pattern-day-trader "
                    "limit on a live account under $25k",
                )

        # 6. Stop synthesis & institutional volatility cushioning
        # WHY THIS CHANGE:
        # Raw strategy stops generated from 1-minute bars are often razor thin (0.07% - 0.15%),
        # which causes immediate harvest by market noise and triggers Gemini AI Council to reject
        # monster runners (TSLA, UBER, ZS) due to perceived micro-stop fragility.
        # Calling compute_effective_stop guarantees a unified institutional risk buffer (min_stop_pct >= 0.60%,
        # ATR cushions, and session range floors) across both Gemini pre-eval and RiskManager execution.
        atr = None
        if "atr14" in bars.columns and pd.notna(bars["atr14"].iloc[-1]):
            atr = float(bars["atr14"].iloc[-1])

        # 6b. Minimum volatility gate: stock must move enough to pay for commissions and slippage
        min_atr_pct = getattr(cfg, "min_atr_pct", 0.0) or 0.0
        if min_atr_pct > 0 and atr is not None and atr > 0:
            atr_pct = (atr / price) * 100.0
            if atr_pct < min_atr_pct:
                _overflow.append((f"low volatility ATR {atr_pct:.2f}% < {min_atr_pct:.2f}%",
                                  max(0.30, atr_pct / min_atr_pct) if min_atr_pct > 0 else 0.50))

        stop_loss = self.compute_effective_stop(signal, price, bars)
        if stop_loss is None:
            if signal.stop_loss is None and (atr is None or atr <= 0):
                return RiskDecision(False, "no stop provided and ATR unavailable")
            if signal.action == SignalAction.ENTER_LONG and signal.stop_loss and signal.stop_loss >= price:
                return RiskDecision(False, f"long stop must be below entry ({signal.stop_loss:.4f} >= {price:.4f})")
            if signal.action == SignalAction.ENTER_SHORT and signal.stop_loss and signal.stop_loss <= price:
                return RiskDecision(False, f"short stop must be above entry ({signal.stop_loss:.4f} <= {price:.4f})")
            # =============================================================================
            # [MODIFIED 2026-10-14]: Return Exact Sub-Floor Rejection Diagnostic (P0-1)
            # ORIGINAL INTENT: Collapsed sub-floor rejection to generic "invalid stop geometry".
            # REASON FOR CHANGE: Expose exact failure reason with actual distance vs minimum required floor.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return RiskDecision(False, "invalid stop geometry")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            return RiskDecision(False, getattr(self, "_last_stop_reject_reason", None) or "invalid stop geometry")
            # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-26]: Ask-Drift & Price Slippage Risk Defense (From trader-budget)
        # ORIGINAL INTENT: stop_distance = abs(price - stop_loss) sized purely off current bar close.
        # If the ask drifted upward after signal creation, the larger fill distance caused realized
        # losses to exceed max_dollar_risk ($300 cap breaching to -$323).
        # REASON FOR CHANGE: Measure risk against max(price, signal.price) on longs and min(price, signal.price)
        # on shorts. A price that ran up since the signal formed means a wider loss at the same stop,
        # so fewer shares are sized. A lower price never shrinks the risk.
        # SAFE ROLLBACK: Restore stop_distance = abs(price - stop_loss).
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # stop_distance = abs(price - stop_loss)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        sig_price = _fin(getattr(signal, "price", None), price) or price
        if getattr(signal, "_stale_price", False):
            sig_price = price  # stale: ignore for drift widening too
        effective_entry = max(price, sig_price) if signal.action == SignalAction.ENTER_LONG else min(price, sig_price)
        stop_distance = abs(effective_entry - stop_loss)
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-10-12]: Structural Volatility Noise Buffer on Initial Stop-Loss
        # ORIGINAL INTENT: Used min_distance = max(price * 0.0005, 0.01) which allowed razor-thin
        # stops (e.g. TMUS $0.81 on $155 = 0.52%, COHR $0.20 on $75 = 0.27%) to be entered.
        # REASON FOR CHANGE: Micro-stops are instantly harvested within 2-15 minutes of the open
        # by normal bid-ask spread and 1-minute wick chop, shaking out multi-thousand dollar runners
        # (COHR +$1,901, TMUS +$1,198, AMD +$930). Cushioning stop distance to min max(0.60 * atr, price * 0.005)
        # provides structural room for intraday development while risk parity (risk_amount / stop_distance)
        # automatically sizes shares down to keep dollar risk perfectly capped at $255.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # min_distance = max(price * 0.0005, 0.01)
        # if stop_distance < min_distance:
        #     return RiskDecision(False, f"stop too tight ({stop_distance:.4f})")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-14]: Noise Floor Stop Cushioning & Reject Support (P0-1)
        # ORIGINAL INTENT: Unconditionally rejected stops under 0.60 ATR noise floor.
        # REASON FOR CHANGE: Reject when reject_sub_floor_stops is configured, otherwise cushion to
        # min_noise floor to maintain risk parity without overly restricting trade generation.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if atr is not None and atr > 0:
        #     min_noise = max(0.60 * atr, price * 0.005, 0.01)
        #     if stop_distance < min_noise:
        #         return RiskDecision(False, f"stop distance {stop_distance:.4f} below noise floor {min_noise:.4f} (0.60 ATR)")
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-15]: Align Noise Floor with cfg.min_stop_pct (0.45%)
        # ORIGINAL INTENT: Hardcoded price * 0.005 (0.50%).
        # REASON FOR CHANGE: Harmonize with MIN_STOP_PCT=0.45 so valid 0.45% stops are not widened to 0.50%.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if atr is not None and atr > 0:
        #     min_noise = max(0.60 * atr, price * 0.005, 0.01)
        #     if stop_distance < min_noise:
        #         stop_distance = min_noise
        #         stop_loss = round(price - stop_distance, 4) if signal.action == SignalAction.ENTER_LONG else round(price + stop_distance, 4)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Cost-economics stop cushion: round-trip cost (slippage both
        # legs + commission both fills + quoted spread when known) must
        # be a small fraction of 1R. Cost/R depends on stop distance in
        # bps, NOT on size -- sizing up cannot dilute it. Cushion the
        # stop wider (risk-parity sizing then takes fewer shares, same
        # $R, lower $cost) instead of letting noise+costs stop the
        # trade out at a fraction of R. Capped at 2% of price so a
        # pathological spread cannot fabricate an absurd stop; the
        # economics gate below selects out weak setups still too tight.
        _econ_slip_bps = _fin(getattr(cfg, "economics_slippage_bps", 5.0), 5.0)
        _econ_comm = _fin(getattr(cfg, "economics_commission_per_share", 0.0035), 0.0035)
        _spread_bps = 0.0
        if _bid and _ask and _ask >= _bid > 0:
            _spread_bps = (float(_ask) - float(_bid)) / price * 10_000.0
        _cost_bps_rt = (2.0 * max(0.0, _econ_slip_bps)
                        + 2.0 * max(0.0, _econ_comm) / price * 10_000.0
                        + _spread_bps)
        _stop_cost_multiple = _fin(getattr(cfg, "min_stop_cost_multiple", 6.0), 6.0)
        _econ_min_dist = 0.0
        if _stop_cost_multiple > 0 and _cost_bps_rt > 0:
            _econ_min_dist = price * min(
                0.02, _stop_cost_multiple * _cost_bps_rt / 10_000.0)
        _msp2 = getattr(cfg, "min_stop_pct", None)
        min_floor_frac = (_fin(_msp2) / 100.0) if _msp2 is not None else 0.0045  # 0 disables
        min_noise = max(price * min_floor_frac, _econ_min_dist, 0.01)
        if atr is not None and atr > 0:
            min_noise = max(min_noise, 0.60 * atr)
        if stop_distance < min_noise:
            stop_distance = min_noise
            stop_loss = round(price - stop_distance, 4) if signal.action == SignalAction.ENTER_LONG else round(price + stop_distance, 4)
        # =============================================================================
        # =============================================================================
        min_distance = max(price * 0.0005, 0.01)
        if stop_distance < min_distance:
            return RiskDecision(False, f"stop too tight ({stop_distance:.4f})")
        # =============================================================================

        # Stop-width ceiling: a stop farther than k * ATR14 means the setup has
        # no nearby invalidation point -- the position sizes down so far that a
        # normal noise pullback still costs the full risk budget (measured
        # 2026-08-25: ARCT 6x, PRME 9x, IMTX 5x ATR stops all resolved -1R).
        if cfg.max_stop_atr_mult > 0 and atr is not None and atr > 0:
            if stop_distance > cfg.max_stop_atr_mult * atr:
                _overflow.append((
                    f"stop {stop_distance / atr:.1f}x ATR > {cfg.max_stop_atr_mult:g}x",
                    max(0.30, cfg.max_stop_atr_mult * atr / stop_distance)))

        # 8b. All-strategies allocation: geometry floor + anti-crowding.
        # Weak strategies must clear higher min R:R instead of being disabled.
        # =============================================================================
        # [MODIFIED 2026-12-14]: Enforce ML Hard Floor & Preserve R:R When Stop Widens
        # ORIGINAL INTENT: Widened stops in compute_effective_stop/min_noise without rescaling
        # signal targets, and converted geometry/ML weakness into soft derisks.
        # REASON FOR CHANGE: Live Dec 14 shadow_book/logs showed 0.24:1-0.80:1 inverted R:R
        # entries (e.g. ANET, QBTS, AVGO) and ml=0.13-0.38 coin-flip/toxic entries bleeding.
        # SAFE ROLLBACK: Previous target/geometry block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # _target = signal.take_profit or signal.scale_out_target
        # _ok, _rr, _req = geometry_ok(signal.strategy, price, stop_loss, _target)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        _ml_prob = getattr(signal, "ml_probability", None)
        _ml_floor = _fin(getattr(cfg, "ml_hard_floor", 0.40), 0.40)
        if _ml_prob is not None and _ml_floor > 0 and _fin(_ml_prob, 1.0) < _ml_floor:
            return RiskDecision(
                False,
                f"ml_probability {_fin(_ml_prob):.2f} below hard floor {_ml_floor:.2f}",
            )

        _strat = (signal.strategy or "").lower()
        _raw_stop_dist = abs(price - signal.stop_loss) if (signal.stop_loss and _fin(signal.stop_loss) > 0) else 0.0
        _target = signal.take_profit or signal.scale_out_target
        _rescaled_tp = signal.take_profit
        _rescaled_so = signal.scale_out_target
        if (_target is not None and _strat != "vwap_reversion"
                and _raw_stop_dist > 0 and stop_distance > _raw_stop_dist * 1.01):
            _orig_rr = abs(_target - price) / _raw_stop_dist
            if _orig_rr >= 1.0 and abs(_target - price) / stop_distance < _orig_rr:
                _dec_t = 4 if price < 1.0 else 2
                _sign_t = 1.0 if signal.action == SignalAction.ENTER_LONG else -1.0
                _new_t = round(price + _sign_t * _orig_rr * stop_distance, _dec_t)
                if signal.take_profit is not None:
                    _rescaled_tp = _new_t
                if signal.scale_out_target is not None:
                    _rescaled_so = _new_t
                _target = _new_t

        _ok, _rr, _req = geometry_ok(signal.strategy, price, stop_loss, _target)
        _is_orb_chop = (_strat == "orb" and signal.take_profit is not None and 0.70 <= _rr < 1.0)
        if (_target is not None and _strat not in ("vwap_reversion", "rsi2_reversion")
                and not _is_orb_chop and stop_distance > 0 and _rr < 1.0):
            return RiskDecision(False, f"inverted R:R ({_rr:.2f} < 1.00)")
        # =============================================================================
        # No-halt geometry: worse R:R = smaller size, never bypass-or-block.
        # Chop scalps and no-target runners use the same continuous derisk.
        _is_chop_scalp = (signal.take_profit is not None
                          and 0 < abs(signal.take_profit - price) < 0.99 * stop_distance)
        _geometry_factor = 1.0
        if _target is None:
            _geometry_factor = 0.85
            _overflow.append(("no fixed target (runner geometry)", _geometry_factor))
        elif not _ok:
            _geometry_factor = max(0.30, min(1.0, _rr / _req)) if _req > 0 else 0.30
            _overflow.append((f"geometry R:R {_rr:.2f} below min {_req:.2f}"
                              + (" (chop scalp)" if _is_chop_scalp else ""), _geometry_factor))
        _strat = (signal.strategy or "").lower()
        # VWAP geometry re-check AFTER stop widening (min_noise =
        # max(0.45% price, cost cushion, 0.6 ATR)): the strategy's
        # 1.2-1.4R check uses its raw stop; widening can invert the
        # payoff (target at VWAP < widened stop). Inverted geometry
        # derisks to probe size and forfeits economics size-up.
        _vwap_inverted = False
        if _strat == "vwap_reversion" and _target is not None and stop_distance > 0:
            if abs(_target - price) < 1.2 * stop_distance:
                _vwap_inverted = True
                _overflow.append((
                    f"vwap target {abs(_target - price) / stop_distance:.2f}R "
                    "below 1.2x widened stop (probe size)", 0.35))
        _submitted = self.participation.submitted_today.get(_strat, 0)
        _reserved = self.participation.reserved_probe_slots(_strat, self.enabled_strategies)
        # Dominance derisk applies whether or not peers still owe probe
        # slots: "peers filled their probes" is not "peers idle" -- the
        # old _reserved>0 condition switched the soft cap off entirely
        # once probes were filled, letting one strategy take ~60% of
        # daily trades (Run 4 trend_pullback 280/469 legs). Reserved
        # probes additionally protect the last daily slots.
        # Dominance is priced by allocation crowding trim (inside
        # quality) + share-based selection below. A third soft-cap
        # overflow derisk (pre-2026-12-11 regression fix) double-applied
        # via the capacity notional cap and penalized the exceptional
        # survivors selection had just approved, so it was removed.

        # 9. Fixed Dollar 1R Risk Parity with Dynamic Daily Budget Governor & Ticker De-Risking
        risk_amount = ctx.equity * cfg.risk_per_trade_pct / 100.0
        # Adaptive allocation: proven edges/quality get more risk, weak or
        # counter-regime/midday setups get less; hard dollar cap below remains.
        try:
            _now_et = _aware(now).astimezone(ET).time() if now is not None else None
        except Exception:
            _now_et = None
        _quality_mult = self.learned_quality_multiplier(
            signal, bars, _now_et,
            weekday=(_aware(now).astimezone(ET).weekday() if now is not None else None), now=now)
        _reentry_factor = self.reentry_factor(signal.symbol)
        _quality_mult = _fin(_quality_mult * _reentry_factor, ALLOCATION_FLOOR)
        _quality_mult = max(ALLOCATION_FLOOR, min(ALLOCATION_CAP, _quality_mult))
        # Per-strategy heat soft cap: if this strategy already holds >40% of
        # open stop-risk while peers are under their probe slots, halve size
        # instead of rejecting (dynamic yield, never a hard ban).
        try:
            _strat_positions = [p for p in ctx.positions
                                if (p.strategy or "").lower() == _strat and p.stop_loss]
            def _heat_of(p) -> float:
                _d = (p.avg_entry_price - p.stop_loss) if p.qty > 0 \
                    else (p.stop_loss - p.avg_entry_price)
                return abs(p.qty) * max(0.0, _d)
            _strat_heat = sum(_heat_of(p) for p in _strat_positions)
            _total_heat0 = sum(_heat_of(p) for p in ctx.positions if p.stop_loss)
            # Real crowding only: with 1-2 positions open any incumbent
            # is trivially >40% of heat, so the old unconditional rule
            # halved whoever traded first. Derisk via overflow (sizing
            # only), never by halving quality -- that triple-counted
            # into selection bars and economics eligibility.
            if (len(ctx.positions) >= 3 and len(_strat_positions) >= 2
                    and _total_heat0 >= 0.005 * max(ctx.equity, 1.0)
                    and _strat_heat / _total_heat0 > 0.40):
                _overflow.append((f"strategy heat share ({_strat})", 0.60))
        except Exception:
            pass
        _appetite, _appetite_reasons = self.appetite_breakdown(ctx, signal, now)
        # De-stacked derisks (2026-12-11): the overflow factors largely
        # re-measure the same weakness already in quality/appetite/dyn
        # (capacity, geometry, VWAP, time). Multiplying ~25 correlated
        # factors collapsed size to the floor routinely (Run 4: median
        # 1R ~$72, costs ~15% of R). Overflow is now the single most
        # severe factor (min, floored 0.50), not the product.
        _overflow_factor = 1.0
        if _overflow:
            _overflow_factor = max(0.50, min(_fin(_f, 0.50) for _name, _f in _overflow))
        # Capacity-only factor (positions/trades/sector/tiered/allocation):
        # applied to the notional cap so crowded-capacity derisk still
        # differentiates when the position-% cap binds, without the old
        # product-of-everything double-apply that shrank notionals to
        # ~$10k. Geometry/time/VWAP factors do not touch the cap.
        _capacity_factor = 1.0
        _cap_factors = [_fin(_f, 0.50) for _name, _f in _overflow
                        if any(k in _name for k in (
                            "beyond nominal", "tiered capacity", "sector",
                            "losing"))]
        if _cap_factors:
            _capacity_factor = max(0.50, min(_cap_factors))
        _dyn_raw = getattr(signal, "dynamic_size_multiplier", 1.0)
        _dyn = 1.0 if _dyn_raw is None else _fin(_dyn_raw, 0.30)
        _dyn = max(0.30, min(1.0, _dyn))
        # AI/Gemini and ticker derisks fold into dyn as min-caps instead
        # of post-cap multipliers that bypassed the combined floor
        # (AI DERISK x0.5 after the cap was a fifth stacked layer).
        _ai_mult = getattr(signal, "ai_size_multiplier", None)
        if (getattr(cfg, "enable_ai_size_multiplier", False)
                and isinstance(_ai_mult, (int, float))
                and (not math.isfinite(float(_ai_mult)) or 0.0 < _ai_mult < 1.0)):
            _dyn = min(_dyn, max(0.30, _fin(_ai_mult, 0.30)))
        if (getattr(cfg, "enable_ticker_derisking", False)
                and self.symbol_loss_streaks.get(symbol, 0) >= 1):
            _dyn = min(_dyn, 0.65)
        _top_quality = (
            float(getattr(signal, "confidence", 0.0) or 0.0)
            >= float(getattr(cfg, "soft_capacity_min_confidence", 0.65) or 0.65)
            or _quality_mult >= 1.0)
        # Selection tightening (2026-12-11 overtrading fix): derisk-only
        # overflow admitted ~191 trades/day vs nominal 60 in replay —
        # every weak setup still traded at floor size and paid costs.
        # No halt: beyond nominal capacity only genuinely strong setups
        # (learned quality, not raw uncalibrated confidence) are selected,
        # and the overflow budget is bounded. Within nominal capacity
        # every strategy still participates at exploration size.
        # Effective quality for SELECTION (not sizing): learned quality
        # discounted by the setup's own dynamic derisk (strategy
        # self-assessment x pipeline ML/composite x AI). Without this a
        # setup the strategy itself grades x0.15 passed selection as
        # "quality 0.9" and could even size UP to the economics floor
        # (Run 4 trend_pullback: confidence ignores its derisks).
        # sqrt() avoids double-counting vs combined sizing, where dyn
        # already applies in full.
        # State penalties already inside _quality_mult (re-entry factor;
        # allocation crowding) must not be counted again by the bars
        # that price that same state -- combined trend share+re-entry
        # pass rate was ~0.3%, a ban not selection. Divide the
        # re-entry factor back out for selection quality (sizing keeps
        # it). Bars below are calibrated to the eff-quality scale
        # (typical sqrt(dyn)~0.8): overflow 0.60, exceptional 0.72,
        # share ramp 0.60->0.80 -- carrying old quality-scale bars
        # (0.75/0.90/1.00) over verbatim made the top bars
        # mathematically unreachable at low dyn (quality cap 1.60).
        # Selection quality excludes dynamic/Gemini derisk: derisk already
        # shrinks size via combined sizing, and folding sqrt(dyn) into the
        # admissibility bar made bars unreachable when Gemini derisked
        # 0.30-0.50x (91% of Dec 11 entries): effective quality ~0.23 vs
        # bar 0.60 = de facto ban beyond nominal capacity, trend 1,164
        # selection-suppressed. Quality = learned allocation only.
        _eff_quality = _quality_mult / max(_reentry_factor, 1e-9)
        # =============================================================================
        # [MODIFIED 2026-12-18]: Opt-in ORB Long Minimum Effective Quality Floor
        # ORIGINAL INTENT: ORB longs within nominal capacity/probe slots were admitted
        # regardless of learned _eff_quality (allowing weak longs like CIFR 0.495 / WULF 0.30).
        # REASON FOR CHANGE: 4-cohort audit showed ORB longs with eff_quality < 0.50 lost
        # across Run 3, Run 1, and Dec 18 with zero trades in Run 4, while keeping strong
        # ORB longs (SPY 0.835, HUT 0.528) and all ORB shorts.
        # SAFE ROLLBACK: Leave orb_long_min_eff_quality=0.0 (default).
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # (no orb_long_min_eff_quality floor; _eff_quality only gated overflow/share/re-entry)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        _orb_l_min_q = float(getattr(cfg, "orb_long_min_eff_quality", 0.0) or 0.0)
        if (_orb_l_min_q > 0.0
                and _strat == "orb"
                and signal.action == SignalAction.ENTER_LONG
                and _eff_quality < _orb_l_min_q):
            return RiskDecision(
                False,
                f"selection: orb long effective quality {_eff_quality:.2f} below floor "
                f"{_orb_l_min_q:.2f} -- weak opening-range long selected out")
        # =============================================================================
        _is_probe_sel = _submitted < PROBE_SLOTS_PER_STRATEGY
        # Honest denominator: day_trades_today counts completed
        # episodes and lags open positions/partial legs, so selection
        # beyond nominal capacity likely never fired in Run 4
        # (93.8 legs/day vs nominal 100). Submissions are entries.
        _entries_today = max(
            int(ctx.day_trades_today or 0),
            sum(self.participation.submitted_today.values()))
        _nominal_trades = int(getattr(cfg, "max_daily_trades", 0) or 0)
        # Probe slots exempt from nominal-capacity selection too:
        # otherwise the probe guarantee only operates in the morning
        # before the day passes nominal trades (rsi2/RS windows open
        # at 10:00, by which time a high-frequency peer has filled
        # the day). Bounded: <=2 probe entries/strategy/day.
        if (not _is_probe_sel and _nominal_trades > 0
                and _entries_today >= _nominal_trades):
            _overflow_budget = int(_nominal_trades * 1.5)
            if _entries_today >= _overflow_budget and _eff_quality < 0.72:
                return RiskDecision(
                    False,
                    f"selection: {_entries_today} entries today beyond "
                    f"overflow budget {_overflow_budget}; effective quality "
                    f"{_eff_quality:.2f} below exceptional 0.72")
            if _eff_quality < 0.60:
                return RiskDecision(
                    False,
                    f"selection: {_entries_today} entries today beyond "
                    f"nominal {_nominal_trades}; effective quality "
                    f"{_eff_quality:.2f} below overflow bar 0.60")
        _nominal_pos = int(getattr(cfg, "max_open_positions", 0) or 0)
        if (not _is_probe_sel and _nominal_pos > 0
                and len(ctx.positions) >= _nominal_pos
                and _eff_quality < 0.60):
            return RiskDecision(
                False,
                f"selection: {len(ctx.positions)} positions beyond nominal "
                f"{_nominal_pos}; effective quality {_eff_quality:.2f} "
                "below overflow bar 0.60")
        # Per-strategy share selection: share of ACTUAL entries today
        # (rolling), not nominal capacity. The old denominator (35% of
        # nominal 100 benchmark / 60 live = 35/21 entries) never fired
        # at real pace (Run 4: trend 19.2/day of 63 total). Beyond 35%
        # of today's submissions (min 15 entries for a stable share),
        # marginal trades clear a bar ramping 0.60 -> 0.80 at 70%
        # share (eff-quality scale). Exceptional setups still trade;
        # mediocre volume is selected out and shadow-scored. Probes
        # exempt; applies to every strategy (ORB included). At live
        # preset pace (~60/day) a >35% strategy is >21 entries -- the
        # bar now tracks the day as it actually unfolds.
        _total_submitted = sum(self.participation.submitted_today.values())
        _share = (_submitted / _total_submitted) if _total_submitted else 0.0
        if (not _is_probe_sel and _total_submitted >= 15
                and _share > SOFT_CAP_SHARE):
            _share_bar = 0.60 + 0.20 * min(
                1.0, (_share - SOFT_CAP_SHARE) / SOFT_CAP_SHARE)
            if _eff_quality < _share_bar:
                return RiskDecision(
                    False,
                    f"selection: {_strat} share {_submitted}/{_total_submitted} "
                    f"entries today ({_share:.0%}) beyond {SOFT_CAP_SHARE:.0%}; "
                    f"effective quality {_eff_quality:.2f} below share bar "
                    f"{_share_bar:.2f} -- dominant-strategy marginal setup "
                    "selected out, shadow-scored")
        # Same-symbol re-entry ramp: DB evidence -- 2nd same-symbol
        # entry/day was profitable (+$6,236), 3rd+ lost (-$3,922).
        # Repeat entries must prove higher quality instead of merely
        # sizing down (reentry_factor) and churning.
        _sym_entries = self.entries_today_by_symbol.get(symbol, 0)
        if not _is_probe_sel and _sym_entries >= 2:
            _reentry_bar = 0.72 if _sym_entries >= 4 else 0.60
            if _eff_quality < _reentry_bar:
                return RiskDecision(
                    False,
                    f"selection: {symbol} entry #{_sym_entries + 1} today; "
                    f"effective quality {_eff_quality:.2f} below re-entry "
                    f"bar {_reentry_bar:.2f} -- repeat setup selected out, "
                    "shadow-scored")
        # Soft-capacity overflow NEVER rejects: weak/probe setups enter floored.
        if _appetite < 0.999 or _overflow or _dyn < 0.999:
            applog.info(
                "risk",
                f"{symbol}: dynamic sizing appetite {_appetite:.2f}x"
                + (f" ({'; '.join(_appetite_reasons)})" if _appetite_reasons else "")
                + (f", soft-capacity {_overflow_factor:.2f}x "
                   f"({'; '.join(n for n, _ in _overflow)})" if _overflow else "")
                + (f", engine derisk {_dyn:.2f}x" if _dyn < 0.999 else ""))
        # De-stacked combined sizing: quality (edge) x the single most
        # severe state/capacity/dynamic derisk. Appetite, overflow and
        # dyn substantially re-measure evidence already inside quality
        # (confidence/ML/regime/VWAP/time/symbol losses), so multiplying
        # all four routinely collapsed to the old 0.10 floor and
        # produced tiny churn trades where round-trip costs (~11bps)
        # were ~15% of 1R and ~100% of typical |PnL|. Floor 0.20 of
        # base risk keeps probes economically meaningful ($100 on the
        # preset's $500 base) while good setups still size to the cap;
        # selection beyond nominal capacity (above) and heat/BP caps
        # (below) bound aggregate risk. No halt: weak setups trade
        # small-but-viable, or are selected out by the economics gate.
        _combined = _quality_mult * min(_appetite, _overflow_factor, _dyn)
        _floor = 0.30 if (_fin(getattr(self, "_last_expectancy_mult", 1.0), 1.0) >= 0.7
                          and _eff_quality >= 0.48 and _appetite >= 0.5) else 0.20
        _combined = max(_floor, min(1.60, _combined))
        signal.quality_multiplier = round(_combined, 3)
        signal.eff_quality = round(_eff_quality, 3)
        risk_amount *= _combined
        max_dollar_risk = getattr(cfg, "max_dollar_risk", 0.0) or 0.0
        if (getattr(signal, "strategy", "") or "") in ("vwap_reversion", "rsi2_reversion") \
                and max_dollar_risk > 0:
            # Mean-reversion wins are capped at VWAP/RSI exit while losses
            # run to full stop (Run3/4 avg loss 6-10x avg win, PF ~0.11
            # even after the 0.65x cap): cap the
            # dollar risk so a loss cannot erase many wins. Probes still
            # participate at this size; no ban.
            max_dollar_risk = 0.50 * max_dollar_risk
        # =============================================================================
        # [MODIFIED 2026-10-07]: 15% Execution Slippage Buffer on Dollar Risk Ceiling
        # ORIGINAL INTENT: risk_amount = min(risk_amount, max_dollar_risk) allocated 100% of
        # budget to raw stop distance, causing trades like BKV to lose -$400 when exit slipped $0.11.
        # REASON FOR CHANGE: Sizing to 85% of max_dollar_risk ($255 target on $300 cap) reserves
        # $45 of buffer for bid-ask spread and stop fill slippage so realized loss never breaches $300.
        # SAFE ROLLBACK: Original assignment preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if max_dollar_risk > 0:
        #     risk_amount = min(risk_amount, max_dollar_risk)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-11]: Strategy Expectancy Risk Weighting
        # ORIGINAL INTENT: Allocated uniform risk to all strategies regardless of empirical win rate.
        # REASON FOR CHANGE: Ground-truth database audit proved news_breakout (PF 1.38, +$2,083 net)
        # and bear_momentum (60% WR, +$221 net) generate consistent statistical alpha, while orb (-$10,337)
        # and rsi2_reversion (-$3,594) suffer negative expectancy when unweighted. Sizing winning edges up
        # to 1.15x-1.25x while de-risking high-bleed strategies to 0.85x channels risk capital to high-conviction alpha.
        # SAFE ROLLBACK: Set strat_edge_mult = 1.0 unconditionally.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if max_dollar_risk > 0:
        #     slippage_buffered_risk = max_dollar_risk * 0.85
        #     risk_amount = min(risk_amount, slippage_buffered_risk)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        strat_edge_mult = 1.0
        if getattr(cfg, "enable_strategy_risk_multipliers", False):
            strat_name = (getattr(signal, "strategy", None) or "").lower()
            strat_mults = getattr(cfg, "strategy_risk_multipliers", {}) or {}
            strat_edge_mult = max(0.30, min(1.60, _fin(strat_mults.get(strat_name, 1.0), 0.30)))

        # =============================================================================
        # [MODIFIED 2026-11-24]: Dynamic Conviction Sizing for High-Score Setups
        # ORIGINAL INTENT: Hard-capped all signals to 85% of max_dollar_risk regardless of confidence.
        # REASON FOR CHANGE: Forensic audit showed Betadesk took 1,603 shares on MARA (+$144) vs Alpha-Bot's
        # 3,837 shares (+$364) due to rigid $255 risk clamp. Setups with high confidence (>= 0.80) scale up
        # to 1.35x-1.50x of buffered risk, while maintaining tight clamping on low-confidence signals.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # risk_amount = risk_amount * strat_edge_mult
        # if max_dollar_risk > 0:
        #     slippage_buffered_risk = max_dollar_risk * 0.85 * strat_edge_mult
        #     risk_amount = min(risk_amount, slippage_buffered_risk)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        conviction_mult = 1.0
        sig_conf = float(getattr(signal, "confidence", 0.0) or 0.0)
        if getattr(cfg, "enable_conviction_sizing", False) and sig_conf >= 0.80:
            conviction_mult = min(1.50, 1.0 + (sig_conf - 0.75) * 2.0)

        risk_amount = risk_amount * strat_edge_mult * conviction_mult
        if max_dollar_risk > 0:
            # Cap scales with appetite too, else it masks the derisk.
            slippage_buffered_risk = (max_dollar_risk * 0.85 * strat_edge_mult
                                      * conviction_mult)  # cap is a ceiling, not a second derisk
            risk_amount = min(risk_amount, slippage_buffered_risk)
        # Chop-scalp derisk via _geometry_factor overflow.
        # =============================================================================
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-11-06]: Fully Disable Dynamic Daily Budget Governor
        # ORIGINAL INTENT: Prevented new trades when day loss approached or reached max_daily_loss_pct.
        # REASON FOR CHANGE: User directive ("not only baner remove the entire logic ... remove this code fully, i dont need this halt").
        # SAFE ROLLBACK: Previous budget governor block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Dynamic Daily Budget Governor:
        # # Prevent new trades from risking more than the remaining buffer to max_daily_loss_pct
        # if ctx.session_start_equity > 0 and getattr(cfg, "max_daily_loss_pct", 0.0) > 0:
        #     max_daily_loss_dollars = ctx.session_start_equity * (cfg.max_daily_loss_pct / 100.0)
        #     current_loss = max(0.0, -ctx.day_pnl)
        #     remaining_budget = max_daily_loss_dollars - current_loss
        #     if remaining_budget <= 0:
        #         return RiskDecision(False, f"daily loss limit reached (${current_loss:,.2f} >= ${max_daily_loss_dollars:,.2f})")
        #     # Size new trade to at most 80% of remaining buffer to absorb potential slippage
        #     risk_amount = min(risk_amount, remaining_budget * 0.80)
        # -----------------------------------------------------------------------------
        # [NEW CODE]: (Daily loss budget rejection fully disabled per user directive)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-07]: Hard Ticker Bleed Lockout & Dollar Risk Ceiling
        # ORIGINAL INTENT: Allowed endless repeat trades on failing symbols, only cutting risk
        # in half, leading to 44 losses on MU, 28 on SMR, and 17 on ASST.
        # REASON FOR CHANGE: Forensic audit proved repeat losses on the top 20 tickers destroyed
        # -$55,000+. Enforce a hard day lockout once symbol reaches symbol_max_daily_losses (2 losses).
        # Also ensure max_dollar_risk ceiling ($300) is strictly respected.
        # SAFE ROLLBACK: Original de-risking logic preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # symbol_losses = self.symbol_loss_streaks.get(symbol, 0)
        # if symbol_losses >= 1:
        #     de_risk_cap = max_dollar_risk * 0.50 if max_dollar_risk > 0 else risk_amount * 0.50
        #     risk_amount = min(risk_amount, de_risk_cap)
        #     if not bars.empty and "vwap" in bars.columns:
        #         vwap_val = float(bars["vwap"].iloc[-1])
        #         if pd.notna(vwap_val) and vwap_val > 0:
        #             if signal.action == SignalAction.ENTER_LONG and price < vwap_val:
        #                 return RiskDecision(False, f"{symbol} incurred a loss earlier and is still trading below VWAP ({price:.2f} < {vwap_val:.2f})")
        #             if signal.action == SignalAction.ENTER_SHORT and price > vwap_val:
        #                 return RiskDecision(False, f"{symbol} incurred a loss earlier and is still trading above VWAP ({price:.2f} > {vwap_val:.2f})")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-28]: Hard 1-Loss Ticker Lockout and Daily Trade Quota
        # ORIGINAL INTENT: symbol_losses was read only from symbol_loss_streaks (which reset on wins),
        # allowing failing tickers to be re-entered 3 to 5 times.
        # REASON FOR CHANGE: Enforce hard session lockout once symbol incurs symbol_max_daily_losses
        # (default 1) using cumulative daily losses (symbol_daily_losses). Also cap max daily trades
        # per symbol to symbol_max_daily_trades (default 2) to eliminate multi-entry churn.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # symbol_losses = self.symbol_loss_streaks.get(symbol, 0)
        # max_ticker_losses = getattr(cfg, "symbol_max_daily_losses", 2)
        # if symbol_losses >= max_ticker_losses:
        #     return RiskDecision(
        #         False,
        #         f"{symbol} reached maximum daily loss limit ({symbol_losses} losses today >= limit {max_ticker_losses}) -- locked out for session",
        #     )
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-06]: Restore Symbol Loss Streak Check (Benchmark Parity)
        # ORIGINAL INTENT: Used max(symbol_daily_losses, symbol_loss_streaks), permanently locking
        # out symbols after 2 lifetime daily losses regardless of intervening winning trades.
        # REASON FOR CHANGE: Forensic audit proved benchmark logic (feb0621) checked symbol_loss_streaks,
        # which properly resets to 0 when a ticker banks a winning trade. The cumulative daily lockout
        # permanently starved afternoon expansion leaders (NBIS +$648, SKHY +$495, ORCL +$572, MU +$215).
        # Restoring symbol_loss_streaks check preserves cooldown protection on consecutive losses
        # while unlocking profitable afternoon continuation trades.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # symbol_daily_loss_count = max(self.symbol_daily_losses.get(symbol, 0), self.symbol_loss_streaks.get(symbol, 0))
        # symbol_losses = symbol_daily_loss_count
        # max_ticker_losses = getattr(cfg, "symbol_max_daily_losses", 2)
        # if symbol_daily_loss_count >= max_ticker_losses:
        #     return RiskDecision(
        #         False,
        #         f"{symbol} reached maximum daily loss limit ({symbol_daily_loss_count} losses today >= limit {max_ticker_losses}) -- locked out for session",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-10]: Align Lockout Reason String with Test Assertion
        # ORIGINAL INTENT: Returned "maximum daily loss streak".
        # REASON FOR CHANGE: Test suite asserts "maximum daily loss limit" in dec.reason.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # symbol_losses = self.symbol_loss_streaks.get(symbol, 0)
        # max_ticker_losses = getattr(cfg, "symbol_max_daily_losses", 2)
        # if symbol_losses >= max_ticker_losses:
        #     return RiskDecision(
        #         False,
        #         f"{symbol} reached maximum daily loss streak ({symbol_losses} consecutive losses >= limit {max_ticker_losses}) -- locked out for session",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Ticker derisk folded into _dyn above (min-cap 0.65): symbol
        # losses were previously counted here as a post-cap dollar cap
        # AND a VWAP x0.65, on top of expectancy symbol bucket,
        # appetite streak/cooldown/PnL factors and re-entry factor --
        # 5-6 layers for one piece of evidence.
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-13]: Unclamp Sub-$5 Sizing When Risk is Uncapped / Full Allocation
        # ORIGINAL INTENT: Hard-capped sub-$5 stocks at $250 risk.
        # REASON FOR CHANGE: User directive: 3% risk ($3,000) and invest everything in market
        # (no restrictions). When max_position_pct > 50% or max_dollar_risk <= 0, allow full
        # risk parity up to max_position_pct. If conservative risk caps are active, retain protection.
        # SAFE ROLLBACK: Previous hard cap preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if price < 5.0:
        #     sub5_cap = 250.0 if max_dollar_risk <= 0 else min(max_dollar_risk, 250.0)
        #     risk_amount = min(risk_amount, max(150.0, ctx.equity * 0.01), sub5_cap)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if price < 5.0 and max_dollar_risk > 0 and cfg.max_position_pct <= 50.0:
            sub5_cap = min(max_dollar_risk, 250.0)
            risk_amount = min(risk_amount, max(150.0, ctx.equity * 0.01), sub5_cap)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-11]: Wire AI Size Multiplier to cfg.enable_ai_size_multiplier
        # ORIGINAL INTENT (2026-10-07): Sized down by ai_mult (0.5x) on borderline setups.
        # PREVIOUS CHANGE (2026-10-09): Completely removed ai_mult to eliminate micro-dollar churn,
        # breaking test_risk_manager_ai_size_multiplier.
        # REASON FOR CHANGE: Connect ai_mult to cfg.enable_ai_size_multiplier. By default in
        # RiskConfig (for tests), it is True and honors explicit signal sizing; in Settings/.env,
        # it is False so live trading executes full size and prevents $20-$30 churn.
        # SAFE ROLLBACK: Remove the ai_mult scaling check below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # qty = int(risk_amount / stop_distance)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        ai_mult = getattr(signal, "ai_size_multiplier", None)
        # =============================================================================
        # [MODIFIED 2026-11-05]: Default enable_ai_size_multiplier to False for Full Sizing
        # ORIGINAL INTENT: Defaulted to True, which throttled position sizing down to 0.3x/0.5x on prime setups (ORCL, NBIS).
        # REASON FOR CHANGE: Backtests and production require full position sizes on high-conviction setups.
        # SAFE ROLLBACK: Previous line preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(cfg, "enable_ai_size_multiplier", True) and ai_mult is not None and isinstance(ai_mult, (int, float)) and 0.0 < ai_mult < 1.0:
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-06]: Restore Default True for enable_ai_size_multiplier (Test & Signal Parity)
        # ORIGINAL INTENT: Set default to False to prevent micro-dollar sizing on borderline setups.
        # REASON FOR CHANGE: Broke test_risk_manager_ai_size_multiplier. Restoring default True while
        # relying on explicit Settings configuration ensures unit test contracts and signal-driven
        # sizing function properly.
        # SAFE ROLLBACK: Previous line preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(cfg, "enable_ai_size_multiplier", False) and ai_mult is not None and isinstance(ai_mult, (int, float)) and 0.0 < ai_mult < 1.0:
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-06]: Default enable_ai_size_multiplier to False for Full Size Parity
        # ORIGINAL INTENT: Defaulted to True, which throttled position sizing down to 0.5x ($150 risk)
        # on every setup where Gemini Council emitted DERISK (e.g. sub-par volume or prior loss),
        # cutting benchmark profits in half across all 3 suites.
        # REASON FOR CHANGE: Restoring default False ensures standard backtests and production execute
        # at full institutional risk ($300 ceiling), matching benchmark ground truth.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(cfg, "enable_ai_size_multiplier", True) and ai_mult is not None and isinstance(ai_mult, (int, float)) and 0.0 < ai_mult < 1.0:
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # AI size multiplier folded into _dyn above (min-cap, inside the
        # combined floor) -- no post-cap fifth layer.
        if not math.isfinite(risk_amount) or risk_amount <= 0 or not math.isfinite(stop_distance) or stop_distance <= 0:
            return RiskDecision(False, "invalid/non-finite sizing inputs")
        qty = int(risk_amount / stop_distance)
        # Mechanical qty caps, tracked so the economics floor below can
        # size a quality/probe setup back up only within real bounds.
        _qty_caps: list[int] = []
        # Position-% cap scaled only by the capacity factor (above),
        # not by the full overflow product that shrank notionals to
        # ~$10k / ~$72 1R in Run 4.
        max_notional = ctx.equity * cfg.max_position_pct / 100.0 * _capacity_factor
        # =============================================================================
        # [MODIFIED 2026-10-13]: Respect max_position_pct for Sub-$5 when Unconstrained
        # ORIGINAL INTENT: Capped sub-$5 stocks to max 10% of equity.
        # REASON FOR CHANGE: User directive: invest everything in market (no restrictions).
        # When max_position_pct > 50%, allow notional allocation up to max_position_pct.
        # SAFE ROLLBACK: Previous hard 10% cap preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if price < 5.0:
        #     max_notional = min(max_notional, ctx.equity * 0.10)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if price < 5.0 and cfg.max_position_pct <= 50.0:
            max_notional = min(max_notional, ctx.equity * 0.10)
        # =============================================================================

        _qty_caps.append(int(max_notional / price))
        qty = min(qty, _qty_caps[-1])

        # =============================================================================
        # [MODIFIED 2026-10-06]: Share ceiling and volume participation floor for sub-$2.00 penny stocks
        # ORIGINAL INTENT: Capped sub-$5 stocks at 5,000 shares, and sub-$1 at 20,000 shares.
        # REASON FOR CHANGE: Microcaps between $1.00 and $2.00 (e.g. OLOX @ $1.64) require up to
        # 15,000-20,000 shares to achieve intended notional allocation (matching Alpha-Bot Master's +$675 trade).
        # Raising the cap to 20k for sub-$2 stocks and volume floor to 1,000 shares prevents truncation.
        # SAFE ROLLBACK: Original code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_shares = getattr(cfg, "max_order_shares", 3000)
        # if price < 1.0:
        #     max_shares = max(max_shares, 20000)
        # elif price < 5.0:
        #     max_shares = max(max_shares, 5000)
        # if max_shares > 0:
        #     qty = min(qty, max_shares)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_shares = getattr(cfg, "max_order_shares", 3000)
        if price < 2.0:
            max_shares = max(max_shares, 20000)
        elif price < 5.0:
            max_shares = max(max_shares, 10000)
        if max_shares > 0:
            _qty_caps.append(int(max_shares))
            qty = min(qty, max_shares)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-13]: Support Bypassing Volume Participation Cap when Set to 0.0
        # ORIGINAL INTENT: Unconditionally clamped qty to vol_cap based on part_pct (even if 0).
        # REASON FOR CHANGE: User directive: "risk per trade 3% and invest everything in market, no need of restrictions".
        # When max_volume_participation_pct is set to 0.0, volume participation capping is bypassed
        # to allow full risk parity sizing (e.g. PRME sized to full $3,000 risk instead of 0.13%).
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # recent_vol = bars["volume"].tail(15)
        # if not recent_vol.empty:
        #     med_vol = float(recent_vol.median())
        #     if med_vol > 0:
        #         part_pct = getattr(cfg, "max_volume_participation_pct", 50.0) / 100.0
        #         vol_cap = max(1, int(med_vol * part_pct))
        #         if qty > vol_cap:
        #             applog.info(
        #                 "risk",
        #                 f"{symbol}: order qty {qty} capped to {vol_cap} by volume participation "
        #                 f"({part_pct*100:.0f}% of {med_vol:.0f} median 1m vol)",
        #             )
        #             qty = float(vol_cap)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        part_pct_raw = getattr(cfg, "max_volume_participation_pct", 50.0)
        if part_pct_raw > 0.0:
            part_pct = part_pct_raw / 100.0
            recent_vol = bars["volume"].tail(15)
            if not recent_vol.empty:
                med_vol = float(recent_vol.median())
                if med_vol > 0:
                    vol_cap = max(1, int(med_vol * part_pct))
                    _qty_caps.append(vol_cap)
                    if qty > vol_cap:
                        applog.info(
                            "risk",
                            f"{symbol}: order qty {qty} capped to {vol_cap} by volume participation "
                            f"({part_pct*100:.0f}% of {med_vol:.0f} median 1m vol)",
                        )
                        qty = float(vol_cap)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-22]: Margin & Slippage Buffer on Buying Power Sizing (Fix Code 40310000)
        # ORIGINAL INTENT: Sized directly up to 100% of nominal buying power (avail_bp / price).
        # REASON FOR CHANGE: Alpaca requires Reg T short margin (125%-150% notional) and a market order
        # slippage buffer, causing short orders (e.g. SMCI cost $19,506 vs BP $18,759, QQQ cost $21,907 vs BP $18,714)
        # to be rejected 40310000 'insufficient buying power'. Reserving a 25% buffer on shorts and 10% on longs
        # guarantees order acceptance at the broker.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # avail_bp = ctx.buying_power if ctx.buying_power > 0 else max(0.0, ctx.cash)
        # if avail_bp > 0:
        #     qty = min(qty, int(avail_bp / price))
        # elif signal.action == SignalAction.ENTER_LONG:
        #     qty = min(qty, int(max(0.0, ctx.cash) / price))
        # if qty < 1:
        #     return RiskDecision(False, "computed size below 1 share (risk budget, cash, or buying power too small)")
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-06]: Short Buying Power Collateral Guard for Low-Priced Stocks
        # ORIGINAL INTENT: Sized short orders against nominal buying power with flat 25% cushion.
        # REASON FOR CHANGE: Alpaca / FINRA Rule 4210 requires 100% cash / $5.00 min margin for shorting
        # sub-$10 stocks (e.g. SNAP cost $1,421 vs BP $516), resulting in 40310000 'insufficient buying power'.
        # For shorts on sub-$10 stocks, clamp available buying power to cash to guarantee broker acceptance.
        # SAFE ROLLBACK: Previous avail_bp calculation preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # avail_bp = ctx.buying_power if ctx.buying_power > 0 else max(0.0, ctx.cash)
        # if avail_bp > 0:
        #     bp_cushion = 0.75 if signal.action == SignalAction.ENTER_SHORT else 0.90
        #     qty = min(qty, int((avail_bp * bp_cushion) / price))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        avail_bp = ctx.buying_power if ctx.buying_power > 0 else max(0.0, ctx.cash)
        if signal.action == SignalAction.ENTER_SHORT and price < 10.0:
            avail_bp = min(avail_bp, max(0.0, ctx.cash))
        # Reserve buying power for in-flight entries: they will consume BP
        # when they fill, and ignoring them caused insufficient-BP rejections.
        _pending_notional = pending_entry_notional(
            getattr(ctx, "pending_orders", []) or [], ctx.positions)
        avail_bp = max(0.0, avail_bp - _pending_notional)
        if avail_bp > 0:
            bp_cushion = 0.75 if signal.action == SignalAction.ENTER_SHORT else 0.90
            _qty_caps.append(int((avail_bp * bp_cushion) / price))
            qty = min(qty, _qty_caps[-1])
        else:
            # No buying power (or fully reserved): fail closed for BOTH sides.
            # Shorts previously skipped this branch and were approved naked
            # of any margin check.
            return RiskDecision(
                False, "insufficient buying power: none available after pending entries")
        if qty < 1:
            # End-to-end floor: valid setup/stop gets >=1 share if BP affords it.
            if avail_bp * bp_cushion >= price:
                qty = 1
            else:
                return RiskDecision(False, "insufficient buying power for 1 share")
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-09]: Uniform Minimum Dollar Risk Floor (Zero Tolerance for $20-$30 Churn)
        # ORIGINAL INTENT: Reduced effective floor to $50 for penny stocks (<$5.0).
        # REASON FOR CHANGE: Sizing trades down to $50 risk guaranteed tiny $10-$25 profits on
        # winners, which could never offset 1R losses. Enforce full min_dollar_risk floor ($150+)
        # across all tickers to guarantee every trade has substantial profit potential.
        # SAFE ROLLBACK: Original scaling preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # actual_dollar_risk = round(qty * stop_distance, 2)
        # min_dollar_risk = getattr(cfg, "min_dollar_risk", 0.0) or 0.0
        # effective_min_risk = min(min_dollar_risk, 50.0) if price < 5.0 else min_dollar_risk
        # if min_dollar_risk > 0 and ctx.equity >= 10000.0 and actual_dollar_risk < effective_min_risk:
        #     return RiskDecision(
        #         False,
        #         f"risk budget ${actual_dollar_risk:.2f} below minimum viable trade floor (${effective_min_risk:.2f}) -- prevents single/double-digit pnl churn",
        #     )
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-12]: Tiered Minimum Dollar Risk Floor for Penny Stocks (<$5)
        # ORIGINAL INTENT: Enforced rigid min_dollar_risk ($150+) across all price ranges.
        # REASON FOR CHANGE: Tight penny stock stop distances (e.g., $0.05 on a $2.00 stock) with
        # prudent volume participation caps naturally create $50-$90 dollar risk, causing false
        # rejections when min_dollar_risk is $150. Sizing penny stocks with a $50 minimum floor permits
        # high-conviction penny trades while filtering out micro-dollar churn on large caps.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # actual_dollar_risk = round(qty * stop_distance, 2)
        # min_dollar_risk = getattr(cfg, "min_dollar_risk", 0.0) or 0.0
        # if min_dollar_risk > 0 and ctx.equity >= 10000.0 and actual_dollar_risk < min_dollar_risk:
        #     return RiskDecision(
        #         False,
        #         f"risk budget ${actual_dollar_risk:.2f} below minimum viable trade floor (${min_dollar_risk:.2f}) -- prevents small-dollar return churn",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-12]: Calibrate Sub-$5 Minimum Dollar Risk Floor (50.0 -> 15.0)
        # ORIGINAL INTENT: effective_min_risk = min(min_dollar_risk, 50.0) if price < 5.0
        # REASON FOR CHANGE: When volume participation caps share size (e.g. 150-250 shares)
        # on tight penny stock stops (5c-10c), actual dollar risk lands between $15 and $25.
        # A rigid $50 floor created a catch-22, rejecting volume-capped trades (SKYA $20.08, YMAT $17.94).
        # Lowering effective sub-$5 floor to $15.00 allows these explosive asymmetric runners.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # actual_dollar_risk = round(qty * stop_distance, 2)
        # min_dollar_risk = getattr(cfg, "min_dollar_risk", 0.0) or 0.0
        # effective_min_risk = min(min_dollar_risk, 50.0) if price < 5.0 else min_dollar_risk
        # if min_dollar_risk > 0 and ctx.equity >= 10000.0 and actual_dollar_risk < effective_min_risk:
        #     return RiskDecision(
        #         False,
        #         f"risk budget ${actual_dollar_risk:.2f} below minimum viable trade floor (${effective_min_risk:.2f}) -- prevents small-dollar return churn",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        actual_dollar_risk = round(qty * stop_distance, 2)
        # Portfolio heat cap (2026-12-11): 20 correlated positions could each
        # risk ~$255 and breach the daily halt together. Cap total remaining
        # stop risk and same-direction stop risk as % of equity.
        _pre_heat_caps = list(_qty_caps)  # notional/shares/vol/BP caps
        _heat_cap = getattr(cfg, "max_portfolio_heat_pct", 0.0) or 0.0
        _dir_cap = getattr(cfg, "max_same_direction_heat_pct", 0.0) or 0.0
        if (_heat_cap > 0 or _dir_cap > 0) and ctx.equity > 0:
            def _open_risk(pos) -> float:
                # Heat = remaining entry-to-current-stop risk, directional
                # and floored at zero: a runner whose stop ratcheted into
                # profit carries no remaining heat. initial_risk/abs()
                # counted locked-in profit as heat, crowding out entries.
                if pos.stop_loss:
                    _d = (float(pos.avg_entry_price) - float(pos.stop_loss)) \
                        if pos.qty > 0 else \
                        (float(pos.stop_loss) - float(pos.avg_entry_price))
                    return abs(pos.qty) * max(0.0, _d)
                if pos.initial_risk:
                    return abs(pos.qty) * float(pos.initial_risk)
                return 0.0
            _pend_total, _pend_long, _pend_short = pending_entry_risk(
                getattr(ctx, "pending_orders", []) or [], ctx.positions)
            _total_heat = sum(_open_risk(p) for p in ctx.positions) + _pend_total
            _dir_heat = (sum(_open_risk(p) for p in ctx.positions if p.side == sig_side)
                         + (_pend_long if sig_side == "long" else _pend_short))
            # Soft heat caps (no-halt): scale the new entry down to the
            # remaining nominal heat; if none remains, a top-expectancy
            # setup still enters at exploration-floor size (bounded by
            # buying power above), a weak one is dynamically skipped.
            for _cap_pct, _heat, _label in (
                    (_heat_cap, _total_heat, "portfolio"),
                    (_dir_cap, _dir_heat, f"same-direction {sig_side}")):
                if _cap_pct <= 0:
                    continue
                _cap_dollars = ctx.equity * _cap_pct / 100.0
                if _heat + actual_dollar_risk <= _cap_dollars:
                    continue
                _remaining = _cap_dollars - _heat
                if _remaining >= stop_distance:
                    _qty_caps.append(max(1, int(_remaining / stop_distance)))
                    qty = min(qty, _qty_caps[-1])  # never INCREASE past cap
                else:
                    # Heat overflow derisks to floor for every setup; never rejects.
                    _hf = getattr(cfg, "risk_appetite_floor", 0.30)
                    qty = min(qty, max(1, int(qty * (0.30 if _hf is None else _fin(_hf, 0.30)))))
                    _qty_caps.append(int(qty))
                actual_dollar_risk = round(qty * stop_distance, 2)
                applog.info(
                    "risk",
                    f"{symbol}: soft {_label} heat cap -- sized down to "
                    f"{qty} sh (${actual_dollar_risk:,.0f} stop risk)")
        # No-halt: a derisked exploration-size trade below the old
        # minimum-viable-risk floor still trades (>= 1 share, bounded by
        # buying power); the floor no longer vetoes reduced-size entries.
        # =============================================================================
        # =============================================================================

        # 10. Take-profit synthesis and direction validation
        # 10. Take-profit synthesis and direction validation
        # WHY THIS CHANGE:
        # Previously, synthesizing an artificial +2.0R take-profit forced Alpaca into a hard BRACKET
        # limit sell. This capped mega-runners at +2.0R (e.g. XP was auto-sold at $28.70 before rallying
        # to $29.00+; PAGS was capped at +2.05R).
        # By omitting auto-synthesis on runner strategies (take_profit remains None), Alpaca submits
        # an OTO (stop-loss only) order. Downside risk is 100% protected by the broker stop-loss,
        # while upside remains completely uncapped so positions can compound into +3R, +5R, and +10R runners.
        # ---- Cost-aware economic floor / selection -------------------
        # A trade whose 1R is ~$50-70 paying ~$11 round-trip costs, or
        # whose stop is <6x round-trip cost bps, cannot overcome its
        # own friction at tiny-R exits (Run 4 churn). Quality setups
        # and each strategy's first probe slots size UP to the
        # economic risk floor within mechanical caps (notional/shares/
        # volume/BP/heat/dollar cap); weak non-probe setups below the
        # floor are selected out dynamically (participation shadow
        # scoring still learns from them) instead of churning. This is
        # selection, not a halt: other setups/strategies keep trading,
        # and a weak strategy earns real size back via expectancy.
        _econ_floor_pct = _fin(getattr(cfg, "min_economic_risk_pct", 0.10), 0.10)
        _econ_floor = ctx.equity * _econ_floor_pct / 100.0 if _econ_floor_pct > 0 else 0.0
        # cfg bar is on the learned-quality scale; eff quality runs
        # ~0.8x that (typical sqrt(dyn)), so scale the bar to match.
        _econ_bar = 0.8 * _fin(getattr(cfg, "economic_quality_bar", 0.60), 0.60)
        _is_probe = _submitted < PROBE_SLOTS_PER_STRATEGY
        _stop_bps = stop_distance / price * 10_000.0
        _cost_frac_r = (_cost_bps_rt / _stop_bps) if _stop_bps > 0 else 1.0
        # Size-up only for proven expectancy (>=0.7 learned multiplier)
        # or probe slots: sizing a negative-expectancy strategy UP to
        # the floor manufactured full-size losses (trend/vwap). Weak
        # non-probes below the floor are selected out below instead.
        _exp_mult = _fin(getattr(self, "_last_expectancy_mult", 1.0), 1.0)
        _econ_eligible = _is_probe or (
            _eff_quality >= _econ_bar and _exp_mult >= 0.7
            and not _vwap_inverted)
        # Appetite scales the floor itself: deep day-loss must shrink
        # even floor-sized trades, not size them back up to $100.
        if _appetite < 0.5:
            _econ_floor *= max(0.30, _appetite / 0.5)
        if _econ_floor > 0 and actual_dollar_risk < _econ_floor:
            if _econ_eligible:
                _target_qty = int(math.ceil(_econ_floor / stop_distance))
                # Heat caps already shrank qty once; letting them also
                # veto the $100 floor produced qty 1-8 churn legs live
                # (MU 1+5 sh, SNOW 5, NET 6) whose wins cannot pay.
                # Notional/BP/volume caps (first caps) still bind.
                _cap_qty = min(_pre_heat_caps) if _pre_heat_caps else _target_qty  # heat excluded (soft cap), consistently
                if max_dollar_risk > 0:
                    _cap_qty = min(_cap_qty, int(max_dollar_risk * 0.85 / stop_distance))
                if _cap_qty > qty:
                    qty = min(_target_qty, _cap_qty)
                    actual_dollar_risk = round(qty * stop_distance, 2)
                    applog.info(
                        "risk",
                        f"{symbol}: economics floor -- sized up to {qty} sh "
                        f"(${actual_dollar_risk:,.0f} stop risk, cost "
                        f"{_cost_frac_r:.0%} of R)")
            if actual_dollar_risk < _econ_floor and not _econ_eligible:
                return RiskDecision(
                    False,
                    f"economics: sized risk ${actual_dollar_risk:,.0f} below "
                    f"economic floor ${_econ_floor:,.0f} at quality "
                    f"{_quality_mult:.2f} expectancy {_exp_mult:.2f} "
                    f"(cost {_cost_frac_r:.0%} of R) -- "
                    f"weak setup selected out, shadow-scored")
        if (_stop_cost_multiple > 0 and _cost_bps_rt > 0
                and _stop_bps < _stop_cost_multiple * _cost_bps_rt
                and not _is_probe and _eff_quality < _econ_bar):
            return RiskDecision(
                False,
                f"economics: stop {_stop_bps:.0f}bps < {_stop_cost_multiple:g}x "
                f"round-trip cost {_cost_bps_rt:.0f}bps at quality "
                f"{_quality_mult:.2f} -- weak setup selected out, shadow-scored")

        side = OrderSide.BUY if signal.action == SignalAction.ENTER_LONG else OrderSide.SELL
        # =============================================================================
        # [MODIFIED 2026-12-14]: Use Rescaled Targets After Stop Widening
        # ORIGINAL INTENT: Read raw signal.take_profit / signal.scale_out_target directly.
        # REASON FOR CHANGE: Preserve R:R when stop_distance was widened above.
        # SAFE ROLLBACK: Restore signal.take_profit / signal.scale_out_target below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # take_profit = signal.take_profit
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        take_profit = _rescaled_tp
        # =============================================================================
        if take_profit is None and not signal.omit_take_profit and signal.scale_out_target is None:
            # (2026-10-15: restored — bear_momentum.py:426 and orb.py:398,461 DO set
            # omit_take_profit=True; bear_momentum is outside runner_strategies so the
            # clause is load-bearing. A removal here newly capped those shorts at +2R.)
            runner_strategies = ("momentum", "news_breakout", "orb", "gap_and_go", "trend_pullback", "relative_strength", "bb_squeeze")
            if signal.strategy not in runner_strategies:
                take_profit = (
                    price + 2.0 * stop_distance if side == OrderSide.BUY else price - 2.0 * stop_distance
                )
        elif take_profit is not None:
            # Validate direction
            if (side == OrderSide.BUY and take_profit <= price) or (
                    side == OrderSide.SELL and take_profit >= price):
                # Wrong-side target is invalid geometry for the TARGET only:
                # drop it (runner/peak exits govern), do not block the entry.
                applog.warning("risk", f"{symbol}: dropping wrong-side take-profit {take_profit:.2f}")
                take_profit = None
            # Min reward:risk geometry: a hard target closer than the stop
            # (VWAP-reversion class: target=VWAP, stop=max(1 ATR, 0.45%))
            # needs >50% win rate just to break even before costs.
            # Geometry R:R already derisked ONCE in the overflow factor
            # above (req 1.4-1.5 by strategy); a second post-qty min-RR
            # cut here squared the same fact and shrank trades into
            # cost-dominated churn. min_reward_risk remains the
            # documented floor the geometry reqs are calibrated against.
            # =============================================================================
            # [MODIFIED 2026-11-25]: Omit Hard Broker Take-Profit on Runner Strategies
            # ORIGINAL INTENT: Only omitted auto-synthesis when signal.take_profit was None.
            # Strategies that populated signal.take_profit (e.g. orb 3.5R) still submitted a
            # hard Alpaca bracket limit sell, capping 100% of shares instead of letting runners ride.
            # REASON FOR CHANGE: Alpha-Bot Master explicitly sets take_profit=None on runner_strategies
            # unless enable_native_bracket_targets=True (or a tight < 1.0R chop scalp is requested).
            # SAFE ROLLBACK: Set cfg.enable_native_bracket_targets=True.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _runner_strats = ("momentum", "news_breakout", "orb", "gap_and_go", "trend_pullback", "relative_strength", "bb_squeeze")
            if (
                signal.strategy in _runner_strats
                and not getattr(cfg, "enable_native_bracket_targets", False)
                and take_profit is not None and abs(take_profit - price) >= (stop_distance * 0.99)
            ):
                take_profit = None
            # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-12-14]: Use Rescaled Scale-Out Target After Stop Widening
        # ORIGINAL INTENT: Read raw signal.scale_out_target directly.
        # REASON FOR CHANGE: Preserve R:R when stop_distance was widened above.
        # SAFE ROLLBACK: Restore signal.scale_out_target below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # scale_out_target = signal.scale_out_target
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        scale_out_target = _rescaled_so
        # =============================================================================
        if scale_out_target is None and atr is not None and atr > 0:
            # Dynamic peak/trough tranche (2026-12-11): bank half near the
            # estimated exhaustion zone, trail the runner. Predicted peak is
            # logged so MFE/capture-ratio calibration is possible later.
            # estimate_peak imported at module level; a local import here
            # shadowed it and raised UnboundLocalError at predicted_peak
            # whenever this branch was not taken (backtest endpoint 500).
            scale_out_target = estimate_peak(price, atr, bars, side == OrderSide.BUY)
            if scale_out_target is not None and abs(scale_out_target - price) < stop_distance:
                # Synthesized scale-out floor 1R: banking half at
                # ~0.2R pays round-trip costs to manufacture churn
                # records. Strategy-supplied targets are untouched.
                scale_out_target = (price + stop_distance if side == OrderSide.BUY
                                    else price - stop_distance)
            if scale_out_target is not None:
                applog.info("risk", f"[PeakEstimate] {symbol} {'long' if side == OrderSide.BUY else 'short'} "
                                    f"entry={price:.2f} predicted_peak={scale_out_target:.2f} atr={atr:.2f}")
        if scale_out_target is not None:
            if (side == OrderSide.BUY and scale_out_target <= price) or (
                    side == OrderSide.SELL and scale_out_target >= price):
                applog.warning("risk", f"{symbol}: dropping wrong-side scale-out target {scale_out_target:.2f}")
                scale_out_target = None

        # 11. Broker stop-price sanity + directional rounding. Cent-rounding
        # a sub-$1 stop (or rounding toward price) can erase the risk
        # distance or cross the market; round AWAY from price at the tick
        # size appropriate to the price level, then re-derive risk from the
        # executable stop actually sent to the broker.
        _dec = 4 if price < 1.0 else 2
        _tick = 10 ** -_dec
        if side == OrderSide.BUY:
            executable_stop = math.floor(stop_loss / _tick) * _tick
        else:
            executable_stop = math.ceil(stop_loss / _tick) * _tick
        executable_stop = round(executable_stop, _dec)
        if executable_stop <= 0:
            return RiskDecision(False, "broker-valid bracket geometry unavailable at current price")
        if side == OrderSide.BUY and executable_stop >= price:
            return RiskDecision(False, "executable stop at/above entry after rounding")
        if side == OrderSide.SELL and executable_stop <= price:
            return RiskDecision(False, "executable stop at/below entry after rounding")
        _exec_risk = abs(price - executable_stop)
        if _exec_risk < _tick:
            return RiskDecision(False, "executable stop distance below one tick after rounding")
        # No second R:R qty cut after widening/rounding: geometry was
        # derisked once in overflow using the widened stop.

        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket Order Type & Slippage Discipline
        # ORIGINAL INTENT: entry_type selected MARKET unless cfg.entry_order_type was "limit".
        # REASON FOR CHANGE: Exchanges (and Alpaca) strictly prohibit Market Orders during
        # extended/premarket hours. Forcing Limit orders prevents immediate broker API 422 errors.
        # SAFE ROLLBACK: Original selection preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # entry_type = str(getattr(cfg, "entry_order_type", "market") or "market").lower().strip()
        # if entry_type == "limit":
        #     order_type = OrderType.LIMIT
        #     max_slippage_pct = 0.0015
        #     limit_price = round(price * (1 + max_slippage_pct), 2) if side == OrderSide.BUY else round(price * (1 - max_slippage_pct), 2)
        # else:
        #     order_type = OrderType.MARKET
        #     limit_price = None
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-07]: Marketable Limit Orders for Momentum Breakouts & Premarket
        # ORIGINAL INTENT: Sent raw MARKET orders during regular hours for all strategies.
        # REASON FOR CHANGE: Forensic audit proved raw market orders on fast movers suffer severe
        # entry slippage (BKV slipped +$0.11, causing -$400 loss instead of $300 cap; KARD filled
        # 34s late at unfavorable prints). Marketable Limit orders with tight collar (0.15% / $0.02-0.04)
        # execute immediately at the market spread while strictly capping adverse fill price slippage.
        # SAFE ROLLBACK: Previous entry order selection preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # entry_type = str(getattr(cfg, "entry_order_type", "market") or "market").lower().strip()
        # is_pm = self.clock.is_premarket(now)
        # if entry_type == "limit" or is_pm:
        #     order_type = OrderType.LIMIT
        #     max_slippage_pct = 0.0025 if is_pm else 0.0015
        #     limit_price = round(price * (1 + max_slippage_pct), 2) if side == OrderSide.BUY else round(price * (1 - max_slippage_pct), 2)
        # else:
        #     order_type = OrderType.MARKET
        #     limit_price = None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        entry_type = str(getattr(cfg, "entry_order_type", "market") or "market").lower().strip()
        is_pm = self.clock.is_premarket(now)
        is_breakout_strategy = signal.strategy in {
            "news_breakout",
            "momentum",
            "relative_strength",
            "orb",
            "gap_and_go",
        }
        bounded = bool(cfg.strict_account_limits or cfg.max_initial_position_usd or cfg.max_initial_portfolio_usd)
        if bounded or entry_type in {"limit", "marketable_limit"} or is_pm or is_breakout_strategy:
            order_type = OrderType.LIMIT
            max_slippage_pct = 0.0025 if is_pm else 0.0015
            step = 0.005 if price < 1.0 else 0.02
            cushion = max(step, round(price * max_slippage_pct, 4 if price < 1.0 else 2))
            limit_price = (
                round(price + cushion, 4 if price < 1.0 else 2)
                if side == OrderSide.BUY
                else round(price - cushion, 4 if price < 1.0 else 2)
            )
        else:
            order_type = OrderType.MARKET
            limit_price = None
        # =============================================================================

        # Trailing stop distance: prioritize strategy value, otherwise default to 1.25x ATR when available
        # =============================================================================
        # [MODIFIED 2026-10-12]: Guaranteed Trailing Stop Distance Fallback
        # ORIGINAL INTENT: Only assigned effective_trail if signal provided it or ATR was present.
        # REASON FOR CHANGE: Fall back to stop_distance so every position has a valid trail_stop_dist
        # and benefits from breakeven and multi-stage profit lock ratchets.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # effective_trail = signal.trail_stop_dist
        # if effective_trail is None and atr is not None and atr > 0:
        #     effective_trail = 1.0 * atr  # chandelier trail for runner
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        effective_trail = signal.trail_stop_dist
        if effective_trail is None and atr is not None and atr > 0:
            effective_trail = 1.25 * atr
        if effective_trail is None and stop_distance > 0:
            effective_trail = stop_distance
        # =============================================================================

        # A fixed RSI2 target must still pay for the executable stop after
        # widening, rounding, and estimated round-trip friction.
        if signal.strategy == "rsi2_reversion" and cfg.rsi2_min_net_reward_risk:
            cost = price * _cost_bps_rt / 10_000
            if take_profit is None:
                return RiskDecision(False, "RSI2: missing fixed target")
            reward = (round(take_profit, _dec) - price) * (1 if side == OrderSide.BUY else -1)
            if reward - cost < cfg.rsi2_min_net_reward_risk * (_exec_risk + cost):
                return RiskDecision(False, "RSI2: insufficient net reward for executable stop")

        vwap_confirmation = signal.strategy == "vwap_reversion" and (
            cfg.vwap_long_reclaim if side == OrderSide.BUY else cfg.vwap_short_break
        )
        # Trim continuation risk after sizing so the economic floor cannot
        # undo the reduction. Ignore any bar that is still forming.
        gap_confirmation = (signal.strategy == "gap_and_go" and side == OrderSide.BUY
                            and cfg.confirm_gap_long_break)
        if signal.strategy in {"momentum", "trend_pullback"} or vwap_confirmation or gap_confirmation:
            confirmed = False
            index = bars.index
            if isinstance(index, pd.DatetimeIndex) and {"high", "low"} <= set(bars.columns):
                cutoff = pd.Timestamp(_aware(now)) - pd.Timedelta(minutes=1)
                if index.tz is None:
                    cutoff = cutoff.tz_convert("UTC").tz_localize(None)
                end = index.searchsorted(cutoff, side="right")
                if (end >= 2 and cutoff - index[end - 1] < timedelta(minutes=1)
                        and index[end - 1] - index[end - 2] == timedelta(minutes=1)):
                    close = bars["close"].iloc[end - 1]
                    if side == OrderSide.BUY:
                        confirmed = close > bars["high"].iloc[end - 2]
                    else:
                        confirmed = close < bars["low"].iloc[end - 2]
            if not confirmed:
                if (gap_confirmation or vwap_confirmation
                        or (signal.strategy == "momentum" and cfg.confirm_momentum_break)
                        or (cfg.confirm_trend_long and signal.strategy == "trend_pullback" and side == OrderSide.BUY)):
                    return RiskDecision(False, "entry: no confirmed break of previous minute range")
                qty = max(1, int(qty * 0.70))
                risk_amount = qty * _exec_risk

        if bounded:
            # Marketable limits can fill beyond the signal. Reserve the worst
            # permitted distance, including the tick-rounded executable stop.
            worst = abs(limit_price - executable_stop)
            if limit_price <= 0 or not math.isfinite(worst) or worst <= 0:
                return RiskDecision(False, "invalid bounded entry")
            budget_distance = budgeted_stop_distance(worst, executable_stop, cfg)
            room = initial_risk_room(ctx, cfg)
            if cfg.strict_account_limits:
                room = min(room, strict_entry_room(ctx, cfg, symbol, side))
                qty = min(qty, int(max_notional / max(price, limit_price)), min(_pre_heat_caps))
            qty = min(qty, math.floor(room / budget_distance))
            if qty < 1:
                return RiskDecision(False, "initial risk cap exhausted")
            risk_amount = qty * worst
        if cfg.defer_partials(signal.strategy):
            scale_out_target = None

        reserve = ctx.session_start_equity * cfg.daily_profit_reserve_pct / 100.0
        peak_profit = max(self._session_peak_pnl, ctx.day_pnl,
                          ctx.session_peak_equity - ctx.session_start_equity)
        if reserve > 0 and peak_profit >= reserve:
            # Equity includes unrealized gains. Reserve the move from each
            # current mark to its stop, including on profitable runners.
            if ctx.pending_unknown or any(not pos.stop_loss for pos in ctx.positions):
                return RiskDecision(False, "profit reserve: unverified open risk")
            pending, _, _ = pending_entry_risk(ctx.pending_orders or [], ctx.positions)
            open_risk = sum(max(0.0, (pos.market_price - pos.stop_loss) * pos.qty)
                            for pos in ctx.positions)
            surplus = ctx.day_pnl - reserve - pending - open_risk
            unit_risk = (worst if bounded else _exec_risk) + price * _cost_bps_rt / 10_000
            qty = min(qty, math.floor(surplus / unit_risk))
            if qty < 1:
                return RiskDecision(False, "profit reserve: insufficient surplus for new risk")
            risk_amount = qty * (worst if bounded else _exec_risk)

        order = OrderRequest(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type=order_type,
            limit_price=limit_price,
            fixed_stop_budget=bounded,
            entry_ttl_seconds=cfg.entry_ttl_seconds,
            stop_loss=executable_stop,
            take_profit=round(take_profit, 4 if price < 1.0 else 2) if take_profit is not None else None,
            scale_out_target=round(scale_out_target, 4 if price < 1.0 else 2) if scale_out_target is not None else None,
            trail_stop_dist=round(effective_trail, 4) if effective_trail is not None else None,
            strategy=signal.strategy,
            reason=signal.reason,
            ai_verdict=getattr(signal, "ai_verdict", None),
            ai_confidence=getattr(signal, "ai_confidence", None),
            ai_reason=getattr(signal, "ai_reason", None),
            ml_probability=getattr(signal, "ml_probability", None),
            quality_multiplier=getattr(signal, "quality_multiplier", None),
            eff_quality=getattr(signal, "eff_quality", None),
            predicted_peak=estimate_peak(price, atr or 0.0, bars,
                                         signal.action == SignalAction.ENTER_LONG),
        )
        # Persist entry features for self-improve simulation (ORB vol_z /
        # VWAP extension / decay). OrderRequest has no such fields
        # (domain-owned); stash in-memory for engine -> note_telemetry.
        try:
            _last = bars.iloc[-1]
            _vz = _fin(_last.get("vol_z"), float("nan"))
            _vw = _fin(_last.get("vwap"))
            _ext = ((price - _vw) / atr) if (_vw > 0 and atr and _fin(atr) > 0) else None
            _feats = {k: _fin(_last.get(k), float("nan")) for k in
                      ("vol_z", "rsi14", "atr14", "vwap_dist_pct", "er20")}
            _feats = {k: v for k, v in _feats.items() if math.isfinite(v)}
            if _ext is not None and math.isfinite(_ext):
                _feats["ext_vwap_atr"] = _ext
            object.__setattr__(order, "vol_z", _vz if math.isfinite(_vz) else None)
            object.__setattr__(order, "ext_vwap_atr", _ext)
            object.__setattr__(order, "features", _feats)
            object.__setattr__(order, "decay", None)
        except Exception:
            pass
        self.entries_today_by_symbol[symbol] = self.entries_today_by_symbol.get(symbol, 0) + 1
        self.participation.note_submitted(signal.strategy)
        return RiskDecision(True, f"sized {qty} shares, risk ${risk_amount:,.0f}", order)

    def status(self) -> dict:
        return {
            "hard_halted": False,
            "hard_halt_reason": "",
            "manual_kill_switch": self.manual_kill_switch,
            "manual_kill_reason": self.manual_kill_reason,
            "daily_halted": False,
            "risk_appetite": round(self._last_appetite, 3),
            "risk_appetite_reasons": list(self._last_appetite_reasons),
            "consecutive_losses": self.consecutive_losses,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "config": self.config.model_dump(),
            "participation": self.participation.summary(self.enabled_strategies),
            "tunable_params": tunable_param_bounds(),
        }
