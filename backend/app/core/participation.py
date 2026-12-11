"""All-strategies participation: allocation bandit, telemetry, shadow book.

Sai's directive (2026-12-11): ALL 10 strategies participate and are made
profitable -- none disabled or starved. Weak strategies are fixed (geometry,
windows, confirmation) and sized down, never zeroed: every enabled strategy
keeps an exploration floor and reserved probe slots, scales up with proven
expectancy, and yields capacity only dynamically. Suppressed (conflict-losing)
signals are shadow-scored so a strategy that keeps losing conflicts still
generates learning evidence instead of going dark.

No per-strategy profit guarantee: this is allocation + measurement machinery
that gives every strategy a fair, evidence-weighted chance in paper mode.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime

# The exact 10 registered strategies (backend/app/strategies/*).
# pullback_rearm is a registered strategy module but is not one of the
# preset's 10 enabled strategies tracked here.
STRATEGY_NAMES: tuple[str, ...] = (
    "orb", "news_breakout", "momentum", "vwap_reversion", "gap_and_go",
    "bear_momentum", "bb_squeeze", "rsi2_reversion", "trend_pullback",
    "relative_strength",
)

# Exploration floor: an enabled strategy's sizing multiplier never drops
# below this, however negative its learned expectancy (probe-size trades).
ALLOCATION_FLOOR = 0.30
ALLOCATION_CAP = 1.60
PROBE_SLOTS_PER_STRATEGY = 2      # reserved daily submissions per strategy
SOFT_CAP_SHARE = 0.35             # one strategy >35% of daily trades yields
STARVATION_SESSIONS = 3           # enabled + no trades for N sessions = warn

# Minimum reward:risk geometry per strategy (target vs effective stop).
# Weak DB performers must clear a higher bar; proven ones a sane floor.
# Applied only when the signal carries a target (runner strategies without
# a fixed target are governed by trailing/peak exits instead).
MIN_REWARD_RISK: dict[str, float] = {
    "orb": 1.5, "news_breakout": 1.5, "momentum": 1.5,
    "vwap_reversion": 1.4, "gap_and_go": 1.5, "bear_momentum": 1.5,
    # Mean-reversion / scale-out-first designs (docs/STRATEGY-RESEARCH.md):
    # nominal R:R is lower by design; expectancy after costs is the bar,
    # so the geometry floor must not force fabricated far targets.
    "bb_squeeze": 1.4, "rsi2_reversion": 1.4, "trend_pullback": 1.4,
    "relative_strength": 1.5,
}

# Per-strategy tunable parameter registry for the self-tuning loop:
# {strategy: {param: (min, max, step)}}. Bounds are deliberately sane --
# tuning may move a strategy within its profitable neighbourhood, not
# into degenerate geometry (e.g. reward_risk below the geometry floor).
# Every key below must exist in that strategy's default_params, otherwise
# base._apply_param_overrides silently drops it and shadow tuning is a
# no-op (verified by test_tunable_params_exist_in_default_params).
_COMMON = {
    "reward_risk": (1.0, 4.0, 0.25),
    "atr_stop_mult": (0.75, 2.5, 0.25),
    "vol_z_min": (0.0, 3.0, 0.25),
}
TUNABLE_PARAMS: dict[str, dict[str, tuple[float, float, float]]] = {
    "orb": {"reward_risk": (1.0, 4.0, 0.25),
            "atr_stop_mult": (0.75, 2.5, 0.25),
            "min_vol_z": (0.5, 3.0, 0.25),
            "short_volume_z_min": (0.0, 2.0, 0.25),
            "long_base_size_multiplier": (0.3, 1.0, 0.05),
            "long_min_rs_score": (0.3, 0.8, 0.05),
            "institutional_vol_z": (1.0, 4.0, 0.5),
            "max_ext_vwap_atr_long": (1.0, 3.5, 0.25),
            "chop_reward_risk": (0.5, 1.5, 0.25)},
    "news_breakout": {"reward_risk": (1.0, 4.0, 0.25),
                      "atr_stop_mult": (0.75, 2.5, 0.25),
                      "min_gap_pct": (2.0, 6.0, 0.5),
                      "min_vol_z": (1.5, 5.0, 0.5),
                      "short_size_multiplier": (0.3, 1.0, 0.1),
                      "short_scale_out_rr": (0.75, 2.5, 0.25),
                      "max_stretch_atr": (1.0, 4.0, 0.25)},
    "momentum": {**_COMMON, "rsi_min": (40.0, 65.0, 2.5),
                 "rsi_max": (65.0, 90.0, 2.5),
                 "short_rsi_floor": (25.0, 45.0, 2.5),
                 "entry_delay_minutes": (5.0, 30.0, 5.0)},
    "vwap_reversion": {"atr_stop_mult": (0.5, 1.5, 0.25),
                       "min_target_atr": (1.0, 3.0, 0.25),
                       "short_min_target_atr": (1.25, 3.5, 0.25),
                       "max_entry_vol_z": (2.0, 8.0, 0.5)},
    "gap_and_go": {"reward_risk": (1.0, 4.0, 0.25),
                   "stop_atr_mult": (0.75, 2.5, 0.25),
                   "vol_z_min": (0.0, 3.0, 0.25),
                   "min_gap_pct": (1.0, 6.0, 0.5),
                   "large_gap_derisk_pct": (4.0, 10.0, 1.0),
                   "time_decay_floor": (0.2, 0.6, 0.1),
                   "max_ext_vwap_atr": (1.0, 4.0, 0.25)},
    "bear_momentum": {**_COMMON, "rsi_min": (35.0, 60.0, 2.5),
                      "rsi_max": (60.0, 85.0, 2.5)},
    "bb_squeeze": {**_COMMON, "width_percentile_threshold": (0.05, 0.4, 0.05),
                   "short_vol_z_min": (0.5, 3.0, 0.25),
                   "short_base_derisk": (0.25, 0.8, 0.05),
                   "short_reward_risk": (0.75, 2.0, 0.25),
                   "min_profit_pct": (0.0, 0.02, 0.005),
                   "max_ext_vwap_atr": (1.0, 3.5, 0.25)},
    "rsi2_reversion": {"reward_risk": (0.75, 2.5, 0.25),
                       "atr_stop_mult": (0.75, 2.0, 0.25),
                       "rsi2_entry": (2.0, 15.0, 1.0),
                       "rsi2_exit": (60.0, 95.0, 5.0),
                       "rsi2_profit_r": (0.0, 1.5, 0.25),
                       "min_stop_pct": (0.002, 0.008, 0.001),
                       "short_size_multiplier": (0.25, 0.8, 0.05)},
    "trend_pullback": {"reward_risk": (1.0, 3.0, 0.25),
                       "min_er20": (0.15, 0.6, 0.05),
                       "max_vol_z": (0.5, 3.0, 0.25),
                       "min_wick_ratio": (0.05, 0.5, 0.05),
                       "max_stop_atr": (1.0, 3.0, 0.25)},
    "relative_strength": {**_COMMON, "long_rs_min": (0.6, 0.95, 0.05),
                          "short_rs_max": (0.05, 0.4, 0.05),
                          "long_vol_z_min": (0.5, 3.0, 0.25),
                          "short_vol_z_min": (0.5, 3.0, 0.25),
                          "long_atr_stop_mult": (0.75, 2.0, 0.25),
                          "short_atr_stop_mult": (0.75, 2.5, 0.25),
                          "long_vwap_tolerance_atr": (0.0, 1.0, 0.25)},
}


def tunable_param_bounds() -> dict[str, dict[str, dict[str, float]]]:
    """JSON-friendly bounds dict exposed via status API for self-tuning."""
    return {s: {p: {"min": lo, "max": hi, "step": step}
                for p, (lo, hi, step) in params.items()}
            for s, params in TUNABLE_PARAMS.items()}


def reward_risk(price: float, stop: float | None, target: float | None) -> float | None:
    if not price or stop is None or target is None:
        return None
    risk = abs(price - stop)
    if risk <= 0:
        return None
    return abs(target - price) / risk


def geometry_ok(strategy: str, price: float, stop: float | None,
                target: float | None) -> tuple[bool, float | None, float]:
    """(ok, actual_rr, required_rr). No target -> ok (runner-managed).

    Wrong-side geometry is never ok: reward_risk() uses abs(), so a long
    with stop ABOVE entry and target BELOW entry (or the short mirror)
    produced a healthy-looking RR for a trade that loses by construction.
    Direction is inferred from the stop side; stop and target must lie on
    opposite sides of entry.
    """
    required = MIN_REWARD_RISK.get((strategy or "").lower(), 1.5)
    def _fin(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if math.isfinite(f) else None
    price_f, stop_f, target_f = _fin(price), _fin(stop), _fin(target)
    if price_f is None or price_f <= 0 or (stop is not None and stop_f is None) \
            or (target is not None and target_f is None):
        return False, None, required
    if stop_f is not None and stop_f == price_f:
        return False, None, required
    if target_f is not None and stop_f is not None and \
            (stop_f - price_f) * (target_f - price_f) > 0:
        return False, reward_risk(price_f, stop_f, target_f), required
    rr = reward_risk(price_f, stop_f, target_f)
    if rr is None:
        return True, None, required
    assert stop is not None and target is not None
    long_geometry = stop_f < price_f < target_f
    short_geometry = target_f < price_f < stop_f
    if not (long_geometry or short_geometry):
        return False, rr, required
    return rr >= required, rr, required


def allocation_multiplier(expectancy_mult: float, setup_factor: float = 1.0,
                          submitted_today: int = 0, total_submitted_today: int = 0,
                          n_enabled: int = len(STRATEGY_NAMES)) -> float:
    """Expectancy-weighted sizing with exploration floor + under-use bonus.

    - Proven expectancy scales size up (cap 1.6x), negative scales down.
    - Never below ALLOCATION_FLOOR while enabled: probe trades keep flowing
      so a recovering strategy can re-prove itself with real fills.
    - A strategy below its fair share of today's submissions (and below its
      probe slots) gets an exploration bonus; a dominant one is trimmed.
    """
    def _fin(v, default):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return default
        return f if math.isfinite(f) else default
    mult = _fin(expectancy_mult, 0.35) * _fin(setup_factor, 0.4)
    if submitted_today < PROBE_SLOTS_PER_STRATEGY:
        mult *= 1.15                      # exploration: fund the probe slots
    elif total_submitted_today >= n_enabled:
        fair_share = total_submitted_today / max(1, n_enabled)
        if submitted_today > 2.0 * fair_share:
            mult *= 0.75                  # crowding trim (soft, not a ban)
        elif submitted_today < 0.5 * fair_share:
            mult *= 1.10                  # under-represented: catch-up bonus
    return max(ALLOCATION_FLOOR, min(ALLOCATION_CAP, mult)) if math.isfinite(mult) else ALLOCATION_FLOOR


@dataclass
class _Counters:
    signals: int = 0
    submitted: int = 0
    filled: int = 0
    closed: int = 0
    suppressed: int = 0
    pnl: float = 0.0
    r_sum: float = 0.0
    r_n: int = 0
    shadow_n: int = 0
    shadow_r_sum: float = 0.0
    gate_rejections: dict[str, int] = field(default_factory=dict)
    last_trade_session: str | None = None


class ParticipationTracker:
    """Per-strategy participation telemetry + starvation detection.

    Persisted via risk_state (to_state/load_state) so counters and the
    session history survive restarts.
    """

    def __init__(self) -> None:
        self.counters: dict[str, _Counters] = {n: _Counters() for n in STRATEGY_NAMES}
        self.sessions: list[str] = []               # session dates seen, in order
        self.signals_today: dict[str, int] = {}
        self.submitted_today: dict[str, int] = {}
        self._today: str | None = None

    def _c(self, strategy: str) -> _Counters:
        return self.counters.setdefault((strategy or "manual").lower(), _Counters())

    def note_session(self, session: date | str) -> None:
        s = session.isoformat() if isinstance(session, date) else str(session)
        if s not in self.sessions:
            self.sessions.append(s)
            self.sessions = self.sessions[-60:]
        if self._today != s:
            self._today = s
            self.signals_today = {}
            self.submitted_today = {}

    def note_signal(self, strategy: str) -> None:
        self._c(strategy).signals += 1
        k = (strategy or "").lower()
        self.signals_today[k] = self.signals_today.get(k, 0) + 1

    def note_submitted(self, strategy: str, session: date | str | None = None) -> None:
        c = self._c(strategy)
        c.submitted += 1
        k = (strategy or "").lower()
        self.submitted_today[k] = self.submitted_today.get(k, 0) + 1
        if session is not None:
            c.last_trade_session = session.isoformat() if isinstance(session, date) else str(session)
        elif self._today:
            c.last_trade_session = self._today

    def note_filled(self, strategy: str) -> None:
        self._c(strategy).filled += 1

    def note_submission_rolled_back(self, strategy: str) -> None:
        """Broker rejected the order: it never counted as a submission."""
        c = self._c(strategy)
        c.submitted = max(0, c.submitted - 1)
        k = (strategy or "").lower()
        if self.submitted_today.get(k, 0) > 0:
            self.submitted_today[k] -= 1
    def note_closed(self, strategy: str, pnl: float, r_multiple: float | None) -> None:
        c = self._c(strategy)
        c.closed += 1
        try:
            _pnl = float(pnl or 0.0)
        except (TypeError, ValueError):
            _pnl = 0.0
        c.pnl += _pnl if math.isfinite(_pnl) else 0.0
        try:
            _r_ok = r_multiple is not None and math.isfinite(float(r_multiple))
        except (TypeError, ValueError):
            _r_ok = False
        if _r_ok:
            c.r_sum += max(-2.0, min(3.0, float(r_multiple)))
            c.r_n += 1

    def note_suppressed(self, strategy: str) -> None:
        self._c(strategy).suppressed += 1

    def note_shadow_outcome(self, strategy: str, r_multiple: float) -> None:
        c = self._c(strategy)
        try:
            _r = float(r_multiple)
        except (TypeError, ValueError):
            return
        if not math.isfinite(_r):
            return  # NaN clamped to +3R by min/max ordering: poison
        c.shadow_n += 1
        c.shadow_r_sum += max(-2.0, min(3.0, _r))

    @staticmethod
    def _gate_category(reason: str) -> str:
        r = (reason or "").lower()
        for key in ("geometry", "conflict", "ml confidence", "composite",
                    "regime", "allocation", "heat", "cooldown", "halt",
                    "daily trade cap", "max open positions", "gemini",
                    "macro spy", "quarantine", "correlated", "liquidity",
                    "illiquid", "pending", "already open"):
            if key in r:
                return key
        return (r.split(":")[0][:40] or "other")

    def note_gate_rejection(self, strategy: str, reason: str) -> None:
        c = self._c(strategy)
        cat = self._gate_category(reason)
        c.gate_rejections[cat] = c.gate_rejections.get(cat, 0) + 1

    def sessions_without_trade(self, strategy: str) -> int:
        c = self._c(strategy)
        if not self.sessions:
            return 0
        if c.last_trade_session is None:
            return len(self.sessions)
        if c.last_trade_session not in self.sessions:
            return len(self.sessions)
        return len(self.sessions) - 1 - self.sessions.index(c.last_trade_session)

    def starvation_warnings(self, enabled: list[str] | tuple[str, ...],
                            n_sessions: int = STARVATION_SESSIONS) -> list[dict]:
        out = []
        for name in enabled:
            gap = self.sessions_without_trade(name)
            if gap >= n_sessions:
                c = self._c(name)
                out.append({
                    "strategy": name,
                    "sessions_without_trade": gap,
                    "signals": c.signals,
                    "top_gate_rejections": dict(
                        sorted(c.gate_rejections.items(), key=lambda kv: -kv[1])[:5]),
                    "warning": (f"{name} enabled but no trades for {gap} sessions "
                                f"({c.signals} signals) -- check gate rejections"),
                })
        return out

    def reserved_probe_slots(self, for_strategy: str, enabled) -> int:
        """Probe slots still owed to OTHER enabled strategies that are
        actively signalling today. Idle strategies reserve nothing, so a
        dominant strategy's soft cap yields when others are idle."""
        owed = 0
        for name in enabled:
            key = str(name).lower()
            if key == str(for_strategy).lower():
                continue
            if self.signals_today.get(key, 0) <= 0:
                continue                      # idle -> no reservation
            owed += max(0, PROBE_SLOTS_PER_STRATEGY - self.submitted_today.get(key, 0))
        return owed

    def summary(self, enabled: list[str] | tuple[str, ...] | None = None) -> dict:
        enabled_set = {str(e).lower() for e in enabled} if enabled is not None else set(STRATEGY_NAMES)
        rows = {}
        for name in STRATEGY_NAMES:
            c = self._c(name)
            rows[name] = {
                "enabled": name in enabled_set,
                "signals": c.signals, "submitted": c.submitted,
                "filled": c.filled, "closed": c.closed,
                "suppressed": c.suppressed,
                "pnl": round(c.pnl, 2),
                "expectancy_r": round(c.r_sum / c.r_n, 3) if c.r_n else None,
                "shadow_n": c.shadow_n,
                "shadow_expectancy_r": (round(c.shadow_r_sum / c.shadow_n, 3)
                                        if c.shadow_n else None),
                "signals_today": self.signals_today.get(name, 0),
                "submitted_today": self.submitted_today.get(name, 0),
                "sessions_without_trade": self.sessions_without_trade(name),
                "gate_rejections": dict(c.gate_rejections),
            }
        return {
            "strategies": rows,
            "sessions_seen": len(self.sessions),
            "starvation_warnings": self.starvation_warnings(sorted(enabled_set)),
            "allocation": {
                "floor": ALLOCATION_FLOOR, "cap": ALLOCATION_CAP,
                "probe_slots_per_strategy": PROBE_SLOTS_PER_STRATEGY,
                "soft_cap_share": SOFT_CAP_SHARE,
            },
        }

    def to_state(self) -> dict:
        return {
            "sessions": self.sessions[-60:],
            "today": self._today,
            "signals_today": dict(self.signals_today),
            "submitted_today": dict(self.submitted_today),
            "counters": {k: {**vars(c)} for k, c in self.counters.items()},
        }

    def load_state(self, state: dict | None) -> None:
        """Restore persisted counters; corrupt fields are dropped/clamped,
        never allowed to crash engine startup."""
        if not isinstance(state, dict):
            return

        def _int(v) -> int:
            try:
                return max(0, int(float(v)))
            except (TypeError, ValueError):
                return 0

        def _float(v) -> float:
            try:
                out = float(v)
            except (TypeError, ValueError):
                return 0.0
            return out if math.isfinite(out) else 0.0

        def _counts(raw) -> dict[str, int]:
            if not isinstance(raw, dict):
                return {}
            return {str(k).lower(): _int(v) for k, v in raw.items()}

        sessions = state.get("sessions")
        self.sessions = [str(x) for x in sessions][-60:] if isinstance(sessions, list) else []
        today = state.get("today")
        self._today = str(today) if today else None
        self.signals_today = _counts(state.get("signals_today"))
        self.submitted_today = _counts(state.get("submitted_today"))
        counters = state.get("counters")
        for name, raw in (counters.items() if isinstance(counters, dict) else []):
            if not isinstance(raw, dict):
                continue
            c = self._c(str(name))
            for f in ("signals", "submitted", "filled", "closed", "suppressed", "r_n", "shadow_n"):
                setattr(c, f, _int(raw.get(f, 0)))
            for f in ("pnl", "r_sum", "shadow_r_sum"):
                setattr(c, f, _float(raw.get(f, 0.0)))
            c.gate_rejections = _counts(raw.get("gate_rejections"))
            lts = raw.get("last_trade_session")
            c.last_trade_session = str(lts) if lts else None


@dataclass
class _Shadow:
    strategy: str
    symbol: str
    is_long: bool
    entry: float
    stop: float | None
    target: float | None
    winner: str
    score: float | None
    reason: str
    opened_at: datetime | None = None
    resolved_r: float | None = None


def _resolve_shadow(callback, sh) -> None:
    """Call on_resolve with context kwargs; older 3-arg callbacks still work."""
    try:
        callback(sh.strategy, sh.is_long, sh.resolved_r,
                 symbol=sh.symbol, entry_time=sh.opened_at)
    except TypeError:
        callback(sh.strategy, sh.is_long, sh.resolved_r)


class ShadowBook:
    """Virtual outcome tracking for conflict-suppressed signals.

    A suppressed signal is tracked as if taken: update(symbol, price)
    resolves it at its stop (-1R) or target (+RR) and reports the R so the
    suppressed strategy still learns (expectancy + participation shadow
    counters) instead of being silently starved by conflict losses.
    """

    def __init__(self, max_open: int = 500, on_resolve=None) -> None:
        self.open: list[_Shadow] = []
        self.resolved: deque[dict] = deque(maxlen=1000)
        self.suppressed_log: deque[dict] = deque(maxlen=1000)
        self.max_open = max_open
        self.on_resolve = on_resolve      # callable(strategy, is_long, r)
        self.last_prices: dict[str, float] = {}
        self._seen_today: set[tuple] = set()

    def record(self, signal, winner_strategy: str, reason: str,
               now: datetime | None = None) -> dict:
        from app.core.domain import SignalAction
        entry = float(signal.price or 0.0)
        target = signal.take_profit or signal.scale_out_target
        rec = {
            "strategy": signal.strategy, "symbol": signal.symbol.upper(),
            "action": str(signal.action), "price": entry,
            "stop_loss": signal.stop_loss, "target": target,
            "score": signal.score, "winner": winner_strategy,
            "reason": reason, "ts": now.isoformat() if now else None,
        }
        # Dedupe: a stateless setup re-emits every bar while its
        # condition holds; one open shadow per strategy+symbol+
        # direction is the learning unit, not one per minute.
        from app.core.domain import SignalAction as _SA
        _key = (signal.strategy, signal.symbol.upper(),
                signal.action == _SA.ENTER_LONG)
        if signal.action in (_SA.ENTER_LONG, _SA.ENTER_SHORT) and (
                _key in self._seen_today or any(
                    sh.strategy == signal.strategy
                    and sh.symbol == signal.symbol.upper()
                    and sh.is_long == (signal.action == _SA.ENTER_LONG)
                    for sh in self.open)):
            return rec
        if signal.action in (_SA.ENTER_LONG, _SA.ENTER_SHORT):
            self._seen_today.add(_key)
        self.suppressed_log.append(rec)
        # Only entries shadow-trade. EXIT / SCALE_OUT_HALF are not shorts:
        # treating every non-long as a short invented losing "short"
        # outcomes that poisoned expectancy for the suppressed strategy.
        _is_long = signal.action == SignalAction.ENTER_LONG
        _stop = signal.stop_loss
        try:
            _geom_ok = (
                math.isfinite(entry) and entry > 0 and _stop is not None
                and math.isfinite(float(_stop)) and float(_stop) > 0
                and ((_is_long and float(_stop) < entry)
                     or (not _is_long and float(_stop) > entry))
                and (not target or (math.isfinite(float(target))
                                    and ((_is_long and float(target) > entry)
                                         or (not _is_long and float(target) < entry)))))
        except (TypeError, ValueError):
            _geom_ok = False
        if _geom_ok and signal.action in (
                SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            self.open.append(_Shadow(
                strategy=signal.strategy, symbol=signal.symbol.upper(),
                is_long=signal.action == SignalAction.ENTER_LONG, entry=entry,
                stop=float(signal.stop_loss),
                target=float(target) if target else None,
                winner=winner_strategy, score=signal.score, reason=reason,
                opened_at=now))
            if len(self.open) > self.max_open:
                self.open = self.open[-self.max_open:]
        return rec

    def update(self, symbol: str, price: float) -> list[dict]:
        """Resolve shadows for `symbol` at `price`; returns resolved rows."""
        try:
            price = float(price)
        except (TypeError, ValueError):
            return []
        if not math.isfinite(price) or price <= 0:
            return []
        self.last_prices[symbol.upper()] = price
        out, keep = [], []
        for sh in self.open:
            if sh.symbol != symbol.upper() or not price:
                keep.append(sh)
                continue
            risk = abs(sh.entry - (sh.stop or sh.entry))
            if risk <= 0:
                continue
            r = None
            # Gap-through fills at the observed price, not exactly -1R /
            # full target; minus ~10bps round-trip cost in R. Cost-free,
            # gap-free shadows overstated suppressed expectancy (Dec 11
            # trend shadow +0.068R gross vs taken losses).
            _cost_r = 0.0010 * sh.entry / risk
            if sh.is_long:
                if sh.stop and price <= sh.stop:
                    r = max(-2.0, (price - sh.entry) / risk)
                elif sh.target and price >= sh.target:
                    r = (sh.target - sh.entry) / risk
            else:
                if sh.stop and price >= sh.stop:
                    r = max(-2.0, (sh.entry - price) / risk)
                elif sh.target and price <= sh.target:
                    r = (sh.entry - sh.target) / risk
            if r is not None:
                r -= _cost_r
            if r is None:
                keep.append(sh)
                continue
            sh.resolved_r = round(r, 3)
            row = {"strategy": sh.strategy, "symbol": sh.symbol,
                   "winner": sh.winner, "shadow_r": sh.resolved_r}
            self.resolved.append(row)
            out.append(row)
            if self.on_resolve:
                _resolve_shadow(self.on_resolve, sh)
        self.open = keep
        return out

    def expire_eod(self) -> list[dict]:
        """Resolve all open shadows at last known price (EOD/session roll)."""
        out = []
        for sh in list(self.open):
            price = self.last_prices.get(sh.symbol)
            risk = abs(sh.entry - (sh.stop or sh.entry))
            if price and risk > 0:
                r = ((price - sh.entry) if sh.is_long else (sh.entry - price)) / risk
                r = max(-2.0, r) - 0.0010 * sh.entry / risk
                if sh.target:
                    r = min(r, abs(sh.target - sh.entry) / risk)
            else:
                r = 0.0
            sh.resolved_r = round(r, 3)
            row = {"strategy": sh.strategy, "symbol": sh.symbol,
                   "winner": sh.winner, "shadow_r": sh.resolved_r, "expired_eod": True}
            self.resolved.append(row); out.append(row)
            if self.on_resolve:
                _resolve_shadow(self.on_resolve, sh)
        self.open = []
        self._seen_today = set()
        # Last prices are session-scoped: carrying them into the next
        # session would expire tomorrow's shadows at yesterday's prices.
        self.last_prices = {}
        return out

    def to_state(self) -> dict:
        return {"open": [vars(s) | {"opened_at": s.opened_at.isoformat() if s.opened_at else None}
                         for s in self.open],
                "resolved": list(self.resolved),
                "suppressed_log": list(self.suppressed_log),
                "seen_today": [list(k) for k in self._seen_today],
                "last_prices": dict(self.last_prices)}

    def load_state(self, data) -> None:
        """Restore shadows; invalid rows are dropped, never crash startup
        and never resurrect a shadow with impossible geometry."""
        if not isinstance(data, dict):
            return
        self.open = []
        for raw in data.get("open") or []:
            if not isinstance(raw, dict):
                continue
            raw = dict(raw)
            ts = raw.get("opened_at")
            try:
                raw["opened_at"] = datetime.fromisoformat(ts) if isinstance(ts, str) else None
                sh = _Shadow(**{k: raw.get(k) for k in _Shadow.__dataclass_fields__})
                sh.entry = float(sh.entry)
                sh.stop = float(sh.stop) if sh.stop is not None else None
                sh.target = float(sh.target) if sh.target is not None else None
            except Exception:
                continue
            if not (math.isfinite(sh.entry) and sh.entry > 0 and sh.stop
                    and math.isfinite(sh.stop) and sh.stop > 0
                    and sh.stop != sh.entry and isinstance(sh.is_long, bool)
                    and isinstance(sh.symbol, str) and sh.symbol):
                continue
            # Stop must be on the loss side for the recorded direction.
            if (sh.is_long and sh.stop > sh.entry) or (not sh.is_long and sh.stop < sh.entry):
                continue
            sh.symbol = sh.symbol.upper()
            self.open.append(sh)
        self.open = self.open[-self.max_open:]

        def _rows(key: str) -> deque:
            raw_rows = data.get(key)
            rows = [r for r in raw_rows if isinstance(r, dict)] \
                if isinstance(raw_rows, list) else []
            return deque(rows, maxlen=1000)

        self.resolved = _rows("resolved")
        self.suppressed_log = _rows("suppressed_log")
        self._seen_today = {
            (str(k[0]), str(k[1]).upper(), bool(k[2]))
            for k in (data.get("seen_today") or [])
            if isinstance(k, (list, tuple)) and len(k) == 3}
        self._seen_today |= {(sh.strategy, sh.symbol, sh.is_long)
                              for sh in self.open}
        prices = data.get("last_prices")
        self.last_prices = {}
        if isinstance(prices, dict):
            for k, v in prices.items():
                try:
                    px = float(v)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(px) and px > 0:
                    self.last_prices[str(k).upper()] = px
    def summary(self) -> dict:
        by: dict[str, list[float]] = {}
        for row in self.resolved:
            by.setdefault(row["strategy"], []).append(row["shadow_r"])
        return {
            "open": len(self.open),
            "suppressed_total": len(self.suppressed_log),
            "resolved_by_strategy": {
                k: {"n": len(v), "avg_r": round(sum(v) / len(v), 3)}
                for k, v in by.items()},
            "recent_suppressed": list(self.suppressed_log)[-20:],
        }
