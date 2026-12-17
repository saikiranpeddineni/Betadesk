"""Safe self-improvement loop (2026-12-11).

The bot may *tune itself*, but only inside a bounded parameter space, only
with out-of-sample + shadow evidence, and never by rewriting its own code.

Loop
----
1. Every closed trade feeds (a) shadow variants -- alternate parameter sets
   scored virtually, never traded -- and (b) a drift monitor.
2. On a cadence (every N closed trades / H hours, or when drift fires) a
   deterministic optimizer searches the bounded space on the *training*
   slice of stored trades with an R-based counterfactual simulator, then
   scores the best candidates on the held-out (out-of-sample) slice and in
   walk-forward folds. The winner becomes a *challenger shadow*, not the
   live configuration.
3. A challenger is auto-promoted to champion only when ALL gates pass:
   OOS score beats the champion by ``promotion_margin_r`` over at least
   ``min_oos_trades`` held-out trades, AND its live shadow expectancy beats
   the champion shadow by the same margin over at least
   ``min_shadow_trades`` fresh trades, AND auto-promotion is allowed for
   the current mode (paper/demo by default; live requires an explicit
   opt-in flag). Promotion is a parameter swap inside the bounds -- the
   risk manager, harvest logic and ORB strategy read the champion.
4. After promotion, fresh trades are monitored: if expectancy over at
   least ``rollback_min_trades`` falls below ``rollback_threshold_r`` and
   trails the previous champion's shadow, the loop auto-rolls-back and
   blacklists that parameter set for a cooldown.
5. A deterministic postmortem reviews the worst trades and queues
   parameter/rule *proposals*. Parameter proposals must pass the same
   backtest (OOS) + shadow gates before promotion. Anything code-level is
   flagged ``requires_human_approval=True`` and is never auto-applied.

Honesty notes
-------------
* The R simulator is a counterfactual approximation over trades that were
  actually taken: filters can only *remove* stored trades (selection
  effect), harvest/scratch exits are modelled from peak R, and sizing is
  proxied from the stored quality multiplier. It ranks parameter sets; it
  does not prove future profit. That is exactly why promotion also needs
  fresh shadow evidence and why rollback exists.
* Nothing here guarantees profitability. Overfitting to stored trades is
  the main failure mode; the OOS slice, walk-forward folds, promotion
  margin, minimum-trade gates and shadow stage are the defences.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.logging import applog

# ---------------------------------------------------------------------------
# Bounded parameter space
# ---------------------------------------------------------------------------

#: name -> (low, high, champion default). Defaults reproduce current live
#: behaviour: quality floor at the 0.4 sizing clamp (no extra derisk),
#: ORB vol_z / extension from the preset, harvest defaults from
#: ``peak.harvest_action``, expectancy prior weight 25 pseudo-trades.
PARAM_BOUNDS: dict[str, tuple[float, float, float]] = {
    "quality_threshold": (0.40, 1.10, 0.40),
    # =========================================================================
    # [MODIFIED 2026-12-15]: Relax ORB Defaults in self_improve Bounded Space
    # ORIGINAL INTENT: orb_min_vol_z=1.00 and orb_max_ext_vwap_atr=2.50 (cap 4.00)
    # reproduced earlier tight presets.
    # REASON FOR CHANGE: Whenever expectancy_prior_strength adjusts,
    # _apply_self_improve_params() overwrote live ORB params with these tight
    # defaults, starving ORB breakouts compared to Betadesk-Peak/Alpha-Bot.
    # SAFE ROLLBACK: Restore (0.0, 2.50, 1.00) and (1.00, 4.00, 2.50).
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "orb_min_vol_z": (0.0, 2.50, 1.00),
    # "orb_max_ext_vwap_atr": (1.00, 4.00, 2.50),
    # -------------------------------------------------------------------------
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align Self-Improve ORB Defaults & Bounds to Option 1 (0.00 / 10.00)
    # ORIGINAL INTENT: Held orb_min_vol_z default 0.50 and orb_max_ext_vwap_atr (1.00, 6.00, 4.50).
    # REASON FOR CHANGE: Option 1 (G_C_PLUS_SYM_10AM) sets active ORB min_vol_z=0.0 and
    # max_ext_vwap_atr=10.0. Keeping ceiling=6.00 clamped 10.0 down via ParamSet.__post_init__,
    # and holding defaults at 0.50/4.50 caused settings_sync & self_improve shadows to diverge
    # from the active preset and risk re-tightening ORB on retune cycles.
    # SAFE ROLLBACK: Restore (0.50) and (1.00, 6.00, 4.50) preserved below.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "orb_min_vol_z": (0.0, 2.50, 0.50),
    # "orb_max_ext_vwap_atr": (1.00, 6.00, 4.50),
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    "orb_min_vol_z": (0.0, 2.50, 0.00),
    "orb_max_ext_vwap_atr": (1.00, 10.00, 10.00),
    # =========================================================================
    "harvest_giveback_peak_r": (0.30, 1.50, 0.50),
    "harvest_giveback_frac": (0.25, 0.75, 0.50),
    "harvest_decay_harvest": (0.50, 0.95, 0.75),
    "scratch_minutes": (5.0, 45.0, 15.0),
    "scratch_peak_r": (0.10, 0.60, 0.25),
    "scratch_exit_r": (-0.60, -0.10, -0.30),
    "expectancy_prior_strength": (5.0, 100.0, 12.0),
}

#: Reference prior strength at which simulated sizing matches stored sizing.
_PRIOR_REFERENCE = 12.0


@dataclass
class ParamSet:
    """One point in the bounded space. Construction always clamps."""

    quality_threshold: float = 0.40
    # =========================================================================
    # [MODIFIED 2026-12-15]: Match Relaxed ORB ParamSet Defaults
    # ORIGINAL INTENT: orb_min_vol_z=1.00, orb_max_ext_vwap_atr=2.50.
    # REASON FOR CHANGE: Keep ParamSet.defaults() consistent with PARAM_BOUNDS.
    # SAFE ROLLBACK: Restore 1.00 and 2.50 below.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # orb_min_vol_z: float = 1.00
    # orb_max_ext_vwap_atr: float = 2.50
    # -------------------------------------------------------------------------
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align ParamSet Field Defaults with PARAM_BOUNDS (Option 1: 0.00 / 10.00)
    # ORIGINAL INTENT: Held 0.50 and 4.50 matching previous PARAM_BOUNDS defaults.
    # REASON FOR CHANGE: Keep ParamSet() direct construction aligned with ParamSet.defaults().
    # SAFE ROLLBACK: Restore 0.50 and 4.50 preserved below.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # orb_min_vol_z: float = 0.50
    # orb_max_ext_vwap_atr: float = 4.50
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    orb_min_vol_z: float = 0.00
    orb_max_ext_vwap_atr: float = 10.00
    # =========================================================================
    harvest_giveback_peak_r: float = 0.50
    harvest_giveback_frac: float = 0.50
    harvest_decay_harvest: float = 0.75
    scratch_minutes: float = 15.0
    scratch_peak_r: float = 0.25
    scratch_exit_r: float = -0.30
    expectancy_prior_strength: float = 12.0

    def __post_init__(self) -> None:
        for name, (lo, hi, default) in PARAM_BOUNDS.items():
            try:
                value = float(getattr(self, name))
            except (TypeError, ValueError):
                value = default
            if not math.isfinite(value):
                value = default
            setattr(self, name, max(lo, min(hi, value)))

    @classmethod
    def defaults(cls) -> ParamSet:
        return cls(**{k: v[2] for k, v in PARAM_BOUNDS.items()})

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> ParamSet:
        if not isinstance(data, Mapping):
            return cls.defaults()
        return cls(**{k: data[k] for k in PARAM_BOUNDS if k in data})

    def to_dict(self) -> dict[str, float]:
        return {k: round(float(getattr(self, k)), 6) for k in PARAM_BOUNDS}

    def fingerprint(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def diff(self, other: ParamSet) -> dict[str, tuple[float, float]]:
        return {
            k: (round(float(getattr(other, k)), 4), round(float(getattr(self, k)), 4))
            for k in PARAM_BOUNDS
            if abs(float(getattr(self, k)) - float(getattr(other, k))) > 1e-9
        }

    def perturbed(self, rng: random.Random, scale: float = 0.18) -> ParamSet:
        """Random neighbour: each param moves with prob 0.6, bounded."""
        out: dict[str, float] = {}
        for name, (lo, hi, _default) in PARAM_BOUNDS.items():
            cur = float(getattr(self, name))
            if rng.random() < 0.6:
                cur += rng.gauss(0.0, scale * (hi - lo))
            out[name] = cur
        return ParamSet(**out)

    @classmethod
    def random(cls, rng: random.Random) -> ParamSet:
        return cls(**{k: rng.uniform(lo, hi) for k, (lo, hi, _d) in PARAM_BOUNDS.items()})


@dataclass
class SelfImproveConfig:
    """Loop configuration; mirrors the ``self_improve_*`` settings flags."""

    enabled: bool = True
    mode: str = "paper"  # demo | paper | live
    auto_promote_paper: bool = True
    auto_promote_live: bool = False  # live promotion needs explicit opt-in
    promotion_margin_r: float = 0.05  # OOS + shadow expectancy edge, in R/trade
    min_oos_trades: int = 40
    min_shadow_trades: int = 30
    min_train_trades: int = 80
    rollback_threshold_r: float = -0.15  # post-promotion expectancy floor
    rollback_min_trades: int = 25
    retune_every_trades: int = 50
    retune_every_hours: float = 24.0
    optimizer_candidates: int = 240
    seed: int = 20261211
    drift_window: int = 40
    max_shadows: int = 8
    trade_buffer: int = 600

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None, mode: str = "paper") -> SelfImproveConfig:
        cfg = cls(mode=mode)
        if isinstance(data, Mapping):
            for key in asdict(cfg):  # all 17 fields
                if key in data and data[key] is not None:
                    raw, cur = data[key], getattr(cfg, key)
                    try:
                        if isinstance(cur, bool):  # bool("false") is True!
                            val = raw if isinstance(raw, bool) else str(raw).strip().lower() in (
                                "1", "true", "yes", "on")
                        elif isinstance(cur, int):
                            val = int(float(raw))
                        elif isinstance(cur, float):
                            val = float(raw)
                            if not math.isfinite(val):
                                continue
                        else:
                            val = str(raw)
                        setattr(cfg, key, val)
                    except (TypeError, ValueError):
                        continue
        cfg.mode = mode
        return cfg

    @property
    def auto_promote_allowed(self) -> bool:
        if not self.enabled:
            return False
        if self.mode == "live":
            return self.auto_promote_live
        if self.mode in ("paper", "demo"):
            return self.auto_promote_paper
        return False  # backtest/unknown modes: shadow only, reproducible


# ---------------------------------------------------------------------------
# Trade normalisation + R-based counterfactual simulator
# ---------------------------------------------------------------------------


def _get(trade: Any, *names: str) -> Any:
    for name in names:
        if isinstance(trade, Mapping):
            if trade.get(name) is not None:
                return trade.get(name)
        elif getattr(trade, name, None) is not None:
            return getattr(trade, name)
    return None


def _f(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def normalize_trade(trade: Any) -> dict[str, Any] | None:
    """Compact, JSON-safe record from a TradeRecord / dict / telemetry row.

    Returns None when the trade has no usable R multiple -- such trades can
    teach the loop nothing and must not dilute expectancy.
    """
    r = _f(_get(trade, "r_multiple", "r", "realized_r"))
    if r is None:
        pnl = _f(_get(trade, "pnl"))
        risk = _f(_get(trade, "initial_risk_per_share", "risk_per_share"))
        qty = _f(_get(trade, "qty"))
        if pnl is not None and risk and qty:
            r = pnl / (abs(risk) * abs(qty))
    if r is None:
        return None
    entry_at = _get(trade, "entry_at", "opened_at", "ts")
    exit_at = _get(trade, "exit_at", "closed_at")

    def _as_dt(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        return None

    entry_dt, exit_dt = _as_dt(entry_at), _as_dt(exit_at)
    hold = _f(_get(trade, "hold_minutes"))
    if hold is None and entry_dt is not None and exit_dt is not None:
        hold = max(0.0, (exit_dt - entry_dt).total_seconds() / 60.0)
    features = _get(trade, "features")
    if not isinstance(features, Mapping):
        features = {}
    ts = exit_at or entry_at
    return {
        "id": str(_get(trade, "id", "trade_id") or "") or None,
        "entry_at": entry_dt.isoformat() if entry_dt else None,
        "exit_at": exit_dt.isoformat() if exit_dt else None,
        "qty": _f(_get(trade, "qty")),
        "pnl": _f(_get(trade, "pnl")),
        "decay": _f(_get(trade, "decay", "momentum_decay"))
        if _get(trade, "decay", "momentum_decay") is not None
        else _f(features.get("decay")),
        "r": max(-3.0, min(5.0, r)),
        "peak_r": _f(_get(trade, "peak_r", "mfe_r")),
        "mae_r": _f(_get(trade, "mae_r")),
        "capture_ratio": _f(_get(trade, "capture_ratio")),
        "quality": _f(_get(trade, "quality_multiplier", "quality")),
        "ml_probability": _f(_get(trade, "ml_probability")),
        "strategy": str(_get(trade, "strategy") or "manual").lower(),
        "side": str(_get(trade, "side") or "long").lower(),
        "symbol": str(_get(trade, "symbol") or "").upper(),
        "exit_reason": str(_get(trade, "exit_reason") or ""),
        "vol_z": _f(_get(trade, "vol_z")) if _get(trade, "vol_z") is not None
        else _f(features.get("vol_z")),
        "ext_vwap_atr": _f(_get(trade, "ext_vwap_atr", "vwap_ext_atr"))
        if _get(trade, "ext_vwap_atr", "vwap_ext_atr") is not None
        else _f(features.get("ext_vwap_atr")),
        "hold_minutes": hold,
        "ts": ts.isoformat() if isinstance(ts, datetime) else (str(ts) if ts else None),
        "features": {str(k): _f(v) for k, v in features.items() if _f(v) is not None},
    }


def simulate_trade_r(params: ParamSet, rec: Mapping[str, Any]) -> float | None:
    """Counterfactual R of one stored trade under ``params``.

    None = the parameter set would not have taken the trade (filtered).
    Unknown fields never filter a trade out -- missing telemetry must not
    masquerade as a bad setup.
    """
    quality = rec.get("quality")
    # Mirror live learned_quality_multiplier: below-threshold quality is
    # DERISKED (x0.6, 0.30 floor), never hard-filtered (no-halt directive).
    eff_quality = quality
    if quality is not None and quality < params.quality_threshold:
        eff_quality = max(0.30, quality * 0.6)
    if rec.get("strategy") == "orb":
        vol_z = rec.get("vol_z")
        if vol_z is not None and vol_z < params.orb_min_vol_z:
            return None
        ext = rec.get("ext_vwap_atr")
        if ext is not None and abs(ext) > params.orb_max_ext_vwap_atr:
            return None

    r = float(rec["r"])
    peak = rec.get("peak_r")
    decay = rec.get("decay")
    # harvest_decay_harvest: exhaustion tranche when stored decay crossed
    # the threshold while in profit (mirrors peak.harvest_action). Half
    # banked partway to peak; blended, not assumed perfect.
    if (decay is not None and decay >= params.harvest_decay_harvest
            and peak is not None and peak > max(r, 0.3)):
        r = 0.5 * r + 0.5 * (r + 0.5 * (peak - r))
    # Harvest giveback: banked tranche at the giveback trigger, runner
    # keeps the realised outcome (mirrors peak.harvest_action semantics).
    if peak is not None and peak >= params.harvest_giveback_peak_r and (decay is None or decay >= 0.5):
        trigger = peak * (1.0 - params.harvest_giveback_frac)
        if r < trigger:
            r = trigger if trigger <= 0.1 else 0.5 * trigger + 0.5 * r
    # Scratch: aged, never showed promise, closed red -- cut near scratch
    # R. Blended 50/50 with the realised outcome: the R at scratch time is
    # unknown, and assuming a perfect scratch exit would flatter every
    # aggressive scratch parameter set the optimizer tries.
    hold = rec.get("hold_minutes")
    if (
        hold is not None
        and hold >= params.scratch_minutes
        and peak is not None
        and peak < params.scratch_peak_r
        and r < params.scratch_exit_r
    ):
        r = 0.5 * params.scratch_exit_r + 0.5 * r

    # Sizing proxy: stronger expectancy prior -> quality differentiation is
    # shrunk toward 1x; weaker prior trusts stored quality more.
    if eff_quality is not None:
        deviation_scale = max(0.5, min(2.0, math.sqrt(_PRIOR_REFERENCE / params.expectancy_prior_strength)))
        weight = max(0.4, min(1.6, 1.0 + (eff_quality - 1.0) * deviation_scale))
        r *= weight
    return r


@dataclass
class Score:
    n_candidates: int = 0
    n_taken: int = 0
    total_r: float = 0.0
    expectancy_r: float = 0.0  # per candidate trade (skips count as 0)
    taken_expectancy_r: float = 0.0  # per taken trade
    win_rate: float = 0.0
    profit_factor: float | None = None
    max_drawdown_r: float = 0.0
    score: float = 0.0  # expectancy minus a small drawdown penalty

    def to_dict(self) -> dict[str, Any]:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(self).items()}


def score_params(params: ParamSet, records: Iterable[Mapping[str, Any]]) -> Score:
    rows = list(records)
    sims = [simulate_trade_r(params, rec) for rec in rows]
    taken = [s for s in sims if s is not None]
    n = len(rows)
    if n == 0:
        return Score()
    total = sum(taken)
    wins = sum(1 for s in taken if s > 0)
    gross_win = sum(s for s in taken if s > 0)
    gross_loss = -sum(s for s in taken if s < 0)
    equity = peak = max_dd = 0.0
    for s in sims:  # chronological as supplied; skips are flat
        equity += s or 0.0
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    expectancy = total / n
    return Score(
        n_candidates=n,
        n_taken=len(taken),
        total_r=round(total, 4),
        expectancy_r=round(expectancy, 4),
        taken_expectancy_r=round(total / len(taken), 4) if taken else 0.0,
        win_rate=round(wins / len(taken), 4) if taken else 0.0,
        profit_factor=round(gross_win / gross_loss, 4) if gross_loss > 0 else None,
        max_drawdown_r=round(max_dd, 4),
        score=round(expectancy - 0.10 * (max_dd / n), 4),
    )


def chronological(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows = [dict(r) for r in records]
    return sorted(rows, key=lambda r: (r.get("ts") or "",))


def walk_forward_score(
    params: ParamSet, records: Iterable[Mapping[str, Any]], folds: int = 4
) -> Score:
    """Aggregate score over expanding-window test folds (all out-of-sample
    relative to the trades before each fold)."""
    rows = chronological(records)
    if len(rows) < folds * 5:
        return score_params(params, rows[len(rows) // 2 :]) if rows else Score()
    fold_size = len(rows) // folds
    test_rows: list[dict[str, Any]] = []
    for i in range(1, folds):
        test_rows.extend(rows[i * fold_size : (i + 1) * fold_size if i < folds - 1 else len(rows)])
    return score_params(params, test_rows)


#: Optional backtest-replay hook: (params) -> Score. Lets the caller plug a
#: full bar-replay backtester in place of / alongside the R simulator.
ReplayHook = Callable[[ParamSet], Score]


@dataclass
class OptimizationResult:
    best: ParamSet
    train_score: Score
    oos_score: Score
    champion_oos_score: Score
    walk_forward: Score
    champion_walk_forward: Score
    n_train: int
    n_oos: int
    candidates_evaluated: int
    replay_score: Score | None = None

    @property
    def oos_edge_r(self) -> float:
        return round(self.oos_score.score - self.champion_oos_score.score, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "best": self.best.to_dict(),
            "train": self.train_score.to_dict(),
            "oos": self.oos_score.to_dict(),
            "champion_oos": self.champion_oos_score.to_dict(),
            "walk_forward": self.walk_forward.to_dict(),
            "champion_walk_forward": self.champion_walk_forward.to_dict(),
            "oos_edge_r": self.oos_edge_r,
            "n_train": self.n_train,
            "n_oos": self.n_oos,
            "candidates_evaluated": self.candidates_evaluated,
            "replay": self.replay_score.to_dict() if self.replay_score else None,
        }


def optimize(
    champion: ParamSet,
    records: Iterable[Mapping[str, Any]],
    config: SelfImproveConfig,
    replay_hook: ReplayHook | None = None,
) -> OptimizationResult | None:
    """Deterministic search: rank on the training slice only, validate the
    top candidates out-of-sample. The OOS slice never selects parameters
    directly -- it only vetoes/confirms, which limits (not eliminates)
    selection bias; the shadow stage is the second defence."""
    rows = chronological(records)
    if len(rows) < config.min_train_trades + config.min_oos_trades:
        return None
    split = max(config.min_train_trades, int(len(rows) * 0.7))
    split = min(split, len(rows) - config.min_oos_trades)
    train, oos = rows[:split], rows[split:]

    rng = random.Random(config.seed)  # deterministic for a given dataset
    candidates: list[ParamSet] = [champion]
    seen = {champion.fingerprint()}
    budget = max(10, config.optimizer_candidates)
    # Mix: local perturbations of the champion (exploit) + global samples.
    while len(candidates) < budget:
        cand = (
            champion.perturbed(rng, scale=0.12 if len(candidates) % 3 else 0.30)
            if len(candidates) % 4
            else ParamSet.random(rng)
        )
        fp = cand.fingerprint()
        if fp in seen:
            continue
        seen.add(fp)
        candidates.append(cand)

    def _distance(cand: ParamSet) -> float:
        # Mean normalised distance from the champion, 0..1. A small
        # complexity penalty keeps challengers near proven settings unless
        # the training evidence is strong -- far-away parameter sets are
        # where counterfactual-simulator overfitting lives.
        return sum(
            abs(float(getattr(cand, k)) - float(getattr(champion, k))) / (hi - lo)
            for k, (lo, hi, _d) in PARAM_BOUNDS.items()
        ) / len(PARAM_BOUNDS)

    ranked = sorted(
        ((score_params(c, train), c) for c in candidates),
        key=lambda pair: pair[0].score - 0.05 * _distance(pair[1]),
        reverse=True,
    )
    champion_oos = score_params(champion, oos)
    # Select on TRAIN only; OOS is a veto/confirmation gate downstream
    # (maybe_retune margin check), never a selection criterion -- picking
    # best-of-top-10 on OOS overfits the holdout it claims to validate.
    best_train, best = ranked[0]
    best_oos = score_params(best, oos)
    replay = None
    if replay_hook is not None:
        try:
            replay = replay_hook(best)
        except Exception as exc:  # noqa: BLE001 - hook must not kill the loop
            applog.warning("self_improve", f"backtest replay hook failed: {exc}")
    return OptimizationResult(
        best=best,
        train_score=best_train,
        oos_score=best_oos,
        champion_oos_score=champion_oos,
        walk_forward=walk_forward_score(best, rows),
        champion_walk_forward=walk_forward_score(champion, rows),
        n_train=len(train),
        n_oos=len(oos),
        candidates_evaluated=len(candidates),
        replay_score=replay,
    )


# ---------------------------------------------------------------------------
# Shadow variants (virtual P&L, never traded)
# ---------------------------------------------------------------------------


@dataclass
class ShadowVariant:
    name: str
    params: ParamSet
    role: str = "challenger"  # champion | challenger | previous | proposal
    n_seen: int = 0
    n_taken: int = 0
    total_r: float = 0.0
    wins: int = 0
    gross_win_r: float = 0.0
    gross_loss_r: float = 0.0
    equity_r: float = 0.0
    peak_equity_r: float = 0.0
    max_drawdown_r: float = 0.0
    created_at: str = ""
    last_seen_at: str = ""
    oos_edge_r: float | None = None  # evidence recorded at creation
    sim_history: list[float] = field(default_factory=list)  # per-candidate sim R (0 = skipped)
    start_after_count: int = 0  # only score trades after creation (proposal/challenger)

    @property
    def expectancy_r(self) -> float:
        return self.total_r / self.n_seen if self.n_seen else 0.0

    def expectancy_last(self, n: int) -> float:
        """Expectancy over the most recent n candidate trades -- the fair
        comparison window against a younger challenger shadow."""
        if n <= 0 or not self.sim_history:
            return 0.0
        window = self.sim_history[-n:]
        return sum(window) / len(window)

    @property
    def win_rate(self) -> float:
        return self.wins / self.n_taken if self.n_taken else 0.0

    def observe(self, rec: Mapping[str, Any], now: datetime | None = None) -> float | None:
        sim = simulate_trade_r(self.params, rec)
        self.n_seen += 1
        self.sim_history = (self.sim_history + [sim if sim is not None else 0.0])[-500:]
        self.last_seen_at = (now or datetime.now(UTC)).isoformat()
        if sim is not None:
            self.n_taken += 1
            self.total_r = round(self.total_r + sim, 6)
            self.equity_r = round(self.equity_r + sim, 6)
            self.peak_equity_r = max(self.peak_equity_r, self.equity_r)
            self.max_drawdown_r = max(self.max_drawdown_r, self.peak_equity_r - self.equity_r)
            if sim > 0:
                self.wins += 1
                self.gross_win_r = round(self.gross_win_r + sim, 6)
            elif sim < 0:
                self.gross_loss_r = round(self.gross_loss_r - sim, 6)
        return sim

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "params": self.params.to_dict(),
            "fingerprint": self.params.fingerprint(),
            "n_seen": self.n_seen,
            "n_taken": self.n_taken,
            "total_r": round(self.total_r, 3),
            "expectancy_r": round(self.expectancy_r, 4),
            "win_rate": round(self.win_rate, 3),
            "max_drawdown_r": round(self.max_drawdown_r, 3),
            "oos_edge_r": self.oos_edge_r,
            "created_at": self.created_at,
        }

    def to_state(self) -> dict[str, Any]:
        data = asdict(self)
        data["params"] = self.params.to_dict()
        return data

    @classmethod
    def from_state(cls, data: Mapping[str, Any]) -> ShadowVariant:
        if not isinstance(data, Mapping) or not data.get("name"):
            raise ValueError("shadow row missing name")
        fields: dict[str, Any] = {}
        for k, v in data.items():
            if k not in cls.__dataclass_fields__ or k == "params":
                continue
            if k in ("n_seen", "n_taken", "wins", "start_after_count"):
                fields[k] = max(0, int(float(v)))
            elif k in ("total_r", "gross_win_r", "gross_loss_r", "equity_r",
                       "peak_equity_r", "max_drawdown_r"):
                fv = _f(v)
                if fv is None:
                    raise ValueError(f"shadow {k} non-finite")
                fields[k] = fv
            elif k == "sim_history":
                if not isinstance(v, list):
                    raise ValueError("sim_history not a list")
                fields[k] = [x for x in (_f(i) for i in v) if x is not None][-500:]
            elif k == "oos_edge_r":
                fields[k] = _f(v)
            elif k == "role":
                fields[k] = v if v in ("champion", "challenger", "previous", "proposal") else "challenger"
            else:
                fields[k] = str(v)
        fields.setdefault("name", str(data["name"]))
        return cls(params=ParamSet.from_dict(data.get("params")), **fields)


# ---------------------------------------------------------------------------
# Drift / regime detection
# ---------------------------------------------------------------------------


def population_stability_index(reference: list[float], current: list[float], bins: int = 10) -> float:
    """PSI between two samples. <0.1 stable, 0.1-0.25 moderate, >0.25 large."""
    if len(reference) < 10 or len(current) < 10:
        return 0.0
    lo, hi = min(reference), max(reference)
    if hi <= lo:
        return 0.0
    def shares(values: list[float]) -> list[float]:
        counts = [0] * bins
        for v in values:
            idx = min(bins - 1, max(0, int((v - lo) / (hi - lo) * bins)))
            counts[idx] += 1
        return [max(c / len(values), 1e-4) for c in counts]

    psi = 0.0
    for ref_share, cur_share in zip(shares(reference), shares(current), strict=True):
        psi += (cur_share - ref_share) * math.log(cur_share / ref_share)
    return round(psi, 4)


@dataclass
class DriftReport:
    n_reference: int = 0
    n_current: int = 0
    expectancy_reference_r: float = 0.0
    expectancy_current_r: float = 0.0
    win_rate_reference: float = 0.0
    win_rate_current: float = 0.0
    capture_reference: float | None = None
    capture_current: float | None = None
    feature_psi: dict[str, float] = field(default_factory=dict)
    feature_mean_shift: dict[str, float] = field(default_factory=dict)
    drifted: bool = False
    reasons: list[str] = field(default_factory=list)
    suggested_prior_strength: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DriftMonitor:
    """Compares the recent window with the window before it.

    Drift does not ban anything: it raises retune/retrain flags and nudges
    the expectancy prior strength inside its bounds (drift -> trust recent
    evidence more, i.e. weaker prior; stability -> restore toward 25).
    """

    def __init__(self, window: int = 40) -> None:
        self.window = max(10, window)
        self.last_report: DriftReport | None = None
        self._drift_baseline_prior: float | None = None
        self.retune_requested = False
        self.retrain_requested = False

    def evaluate(self, records: list[Mapping[str, Any]], current_prior: float = 25.0) -> DriftReport:
        rows = chronological(records)
        current = rows[-self.window :]
        reference = rows[-2 * self.window : -self.window] if len(rows) >= 2 * self.window else rows[: -self.window]
        report = DriftReport(n_reference=len(reference), n_current=len(current))
        if len(current) < 10 or len(reference) < 10:
            self.last_report = report
            return report

        def mean(values: list[float]) -> float:
            return statistics.fmean(values) if values else 0.0

        report.expectancy_reference_r = round(mean([float(r["r"]) for r in reference]), 4)
        report.expectancy_current_r = round(mean([float(r["r"]) for r in current]), 4)
        report.win_rate_reference = round(mean([1.0 if float(r["r"]) > 0 else 0.0 for r in reference]), 4)
        report.win_rate_current = round(mean([1.0 if float(r["r"]) > 0 else 0.0 for r in current]), 4)
        for attr, rows_ in (("capture_reference", reference), ("capture_current", current)):
            caps = [float(r["capture_ratio"]) for r in rows_ if r.get("capture_ratio") is not None]
            setattr(report, attr, round(mean(caps), 4) if caps else None)

        feature_names: set[str] = set()
        for rec in reference + current:
            feature_names.update((rec.get("features") or {}).keys())
            for key in ("quality", "ml_probability", "vol_z", "ext_vwap_atr"):
                if rec.get(key) is not None:
                    feature_names.add(key)
        for name in sorted(feature_names):
            def values(rows_: list[Mapping[str, Any]], name: str = name) -> list[float]:
                out = []
                for rec in rows_:
                    v = rec.get(name)
                    if v is None:
                        v = (rec.get("features") or {}).get(name)
                    if v is not None:
                        out.append(float(v))
                return out

            ref_vals, cur_vals = values(reference), values(current)
            if len(ref_vals) >= 10 and len(cur_vals) >= 10:
                report.feature_psi[name] = population_stability_index(ref_vals, cur_vals)
                ref_std = statistics.pstdev(ref_vals) or 1.0
                report.feature_mean_shift[name] = round(
                    (mean(cur_vals) - mean(ref_vals)) / ref_std, 3
                )

        reasons: list[str] = []
        if report.expectancy_current_r < report.expectancy_reference_r - 0.20:
            reasons.append(
                f"expectancy {report.expectancy_reference_r:+.2f}R -> {report.expectancy_current_r:+.2f}R"
            )
        if report.win_rate_current < report.win_rate_reference - 0.15:
            reasons.append(f"win rate {report.win_rate_reference:.0%} -> {report.win_rate_current:.0%}")
        if (
            report.capture_reference is not None
            and report.capture_current is not None
            and report.capture_current < report.capture_reference - 0.15
        ):
            reasons.append(f"capture {report.capture_reference:.2f} -> {report.capture_current:.2f}")
        for name, psi in report.feature_psi.items():
            if psi > 0.25:
                reasons.append(f"feature drift {name} PSI={psi:.2f}")
        report.reasons = reasons
        report.drifted = bool(reasons)
        lo, hi, _ = PARAM_BOUNDS["expectancy_prior_strength"]
        if report.drifted:
            # Baseline captured once on drift onset: current*0.7 on every
            # trade compounded the prior to its floor within ~10 trades.
            if self._drift_baseline_prior is None:
                self._drift_baseline_prior = current_prior
            report.suggested_prior_strength = round(
                max(lo, min(hi, self._drift_baseline_prior * 0.7)), 2)
            self.retune_requested = True
            self.retrain_requested = True
        else:
            self._drift_baseline_prior = None
            report.suggested_prior_strength = round(
                max(lo, min(hi, current_prior + (25.0 - current_prior) * 0.25)), 2
            )
        self.last_report = report
        return report


# ---------------------------------------------------------------------------
# Postmortem proposals
# ---------------------------------------------------------------------------


@dataclass
class Proposal:
    id: str
    kind: str  # parameter | rule | code
    title: str
    rationale: str
    params: dict[str, float] | None = None  # full ParamSet for parameter kind
    requires_human_approval: bool = False
    status: str = "queued"  # queued|shadow|promoted|rejected|awaiting_human
    evidence: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


#: Optional LLM hook: (worst_records, champion) -> list[Proposal]. Default
#: is the deterministic reviewer below; an LLM may *propose*, never apply.
LLMProposalHook = Callable[[list[dict[str, Any]], ParamSet], list[Proposal]]


def deterministic_postmortem(
    records: list[Mapping[str, Any]], champion: ParamSet, worst_n: int = 25
) -> list[Proposal]:
    """Review the worst trades and queue bounded parameter proposals.

    Patterns checked (each needs a minimum count so one bad trade cannot
    steer the bot): low-quality losers, ORB low-volume / over-extended
    losers, peak-giveback round-trips, aged nowhere scratches, and a
    concentrated strategy/direction bleed (code/rule level -> human).
    """
    rows = chronological(records)
    if len(rows) < 20:
        return []
    worst = sorted(rows, key=lambda r: float(r["r"]))[:worst_n]
    losers = [r for r in worst if float(r["r"]) < 0]
    proposals: list[Proposal] = []
    now = datetime.now(UTC).isoformat()

    def add(kind: str, title: str, rationale: str, params: ParamSet | None,
            evidence: dict[str, Any]) -> None:
        proposals.append(Proposal(
            id=hashlib.sha256(f"{title}|{rationale}|{now}".encode()).hexdigest()[:12],
            kind=kind, title=title, rationale=rationale,
            params=params.to_dict() if params else None,
            requires_human_approval=(kind != "parameter"),
            status="awaiting_human" if kind != "parameter" else "queued",
            evidence=evidence, created_at=now,
        ))

    low_q = [r for r in losers if r.get("quality") is not None and float(r["quality"]) < 0.7]
    if len(low_q) >= 5:
        p = ParamSet.from_dict(champion.to_dict())
        p.quality_threshold = min(PARAM_BOUNDS["quality_threshold"][1], champion.quality_threshold + 0.15)
        add("parameter", "Raise quality threshold",
            f"{len(low_q)} of the {len(losers)} worst trades had quality < 0.7 "
            f"(avg {statistics.fmean(float(r['r']) for r in low_q):+.2f}R).",
            ParamSet.from_dict(p.to_dict()), {"low_quality_losers": len(low_q)})

    orb_losers = [r for r in losers if r.get("strategy") == "orb"]
    low_vol = [r for r in orb_losers if r.get("vol_z") is not None and float(r["vol_z"]) < champion.orb_min_vol_z + 0.5]
    if len(low_vol) >= 4:
        p = ParamSet.from_dict({**champion.to_dict(),
                                "orb_min_vol_z": champion.orb_min_vol_z + 0.4})
        add("parameter", "Raise ORB volume confirmation",
            f"{len(low_vol)} worst ORB losers entered on weak volume confirmation.",
            p, {"orb_low_vol_losers": len(low_vol)})
    extended = [r for r in orb_losers
                if r.get("ext_vwap_atr") is not None and abs(float(r["ext_vwap_atr"])) > champion.orb_max_ext_vwap_atr - 0.5]
    if len(extended) >= 4:
        p = ParamSet.from_dict({**champion.to_dict(),
                                "orb_max_ext_vwap_atr": champion.orb_max_ext_vwap_atr - 0.4})
        add("parameter", "Tighten ORB VWAP-extension cap",
            f"{len(extended)} worst ORB losers were already extended from VWAP.",
            p, {"orb_extended_losers": len(extended)})

    round_trips = [r for r in rows if r.get("peak_r") is not None
                   and float(r["peak_r"]) >= 0.5 and float(r["r"]) <= 0]
    if len(round_trips) >= 5:
        p = ParamSet.from_dict({**champion.to_dict(),
                                "harvest_giveback_frac": champion.harvest_giveback_frac - 0.1})
        add("parameter", "Harvest giveback earlier",
            f"{len(round_trips)} trades peaked >= +0.5R and closed red.",
            p, {"round_trips": len(round_trips)})

    scratches = [r for r in losers if r.get("hold_minutes") is not None
                 and float(r["hold_minutes"]) >= champion.scratch_minutes
                 and r.get("peak_r") is not None and float(r["peak_r"]) < champion.scratch_peak_r]
    if len(scratches) >= 5:
        p = ParamSet.from_dict({**champion.to_dict(),
                                "scratch_minutes": champion.scratch_minutes - 5.0})
        add("parameter", "Scratch nowhere trades sooner",
            f"{len(scratches)} aged losers never peaked above {champion.scratch_peak_r}R.",
            p, {"aged_nowhere_losers": len(scratches)})

    # Concentrated bleed by strategy/direction is a rule/code question.
    buckets: dict[str, list[float]] = {}
    for rec in rows:
        buckets.setdefault(f"{rec.get('strategy')}|{rec.get('side')}", []).append(float(rec["r"]))
    for key, values in sorted(buckets.items()):
        if len(values) >= 20 and statistics.fmean(values) < -0.25:
            add("code", f"Review {key} entry logic",
                f"{key}: {len(values)} trades, expectancy {statistics.fmean(values):+.2f}R. "
                "Entry-logic changes are code-level and need human approval.",
                None, {"bucket": key, "n": len(values),
                       "expectancy_r": round(statistics.fmean(values), 3)})
    return proposals


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


class SelfImprovementEngine:
    """Champion/challenger loop with shadow scoring and rollback.

    Persistence is a plain JSON dict (``to_state``/``load_state``) designed
    to ride inside the existing ``risk_state`` setting, like expectancy.
    """

    def __init__(
        self,
        config: SelfImproveConfig | None = None,
        champion: ParamSet | None = None,
        replay_hook: ReplayHook | None = None,
        llm_hook: LLMProposalHook | None = None,
    ) -> None:
        self.config = config or SelfImproveConfig()
        self.champion = champion or ParamSet.defaults()
        self.previous_champion: ParamSet | None = None
        self.replay_hook = replay_hook
        self.llm_hook = llm_hook
        self.shadows: dict[str, ShadowVariant] = {}
        self._ensure_champion_shadow()
        self.proposals: list[Proposal] = []
        self.events: list[dict[str, Any]] = []
        self.buffer: list[dict[str, Any]] = []
        self.drift = DriftMonitor(window=self.config.drift_window)
        self.trades_since_retune = 0
        self.last_retune_at: datetime | None = None
        self.last_optimization: dict[str, Any] | None = None
        self._promoted_at_trade_count: int | None = None
        self._post_promotion_r: list[float] = []
        self._blacklist: dict[str, str] = {}  # fingerprint -> ISO expiry
        self.total_trades_seen = 0
        self._seen_trade_ids: list[str] = []  # dedupe partial/replayed feeds
        self._last_prior_adjust_at_count: int | None = None

    # ---- helpers ----
    def _ensure_champion_shadow(self) -> ShadowVariant:
        shadow = self.shadows.get("champion")
        if shadow is None:
            shadow = ShadowVariant(
                name="champion", params=self.champion, role="champion",
                created_at=datetime.now(UTC).isoformat(),
            )
            self.shadows["champion"] = shadow
        elif shadow.params.fingerprint() != self.champion.fingerprint():
            # In-place param sync (e.g. drift prior nudge) keeps the
            # comparison history; promotion/rollback delete the shadow
            # first when a genuinely fresh champion window is wanted.
            shadow.params = self.champion
        return shadow

    def _event(self, kind: str, detail: str, **extra: Any) -> dict[str, Any]:
        event = {"ts": datetime.now(UTC).isoformat(), "kind": kind, "detail": detail, **extra}
        self.events = (self.events + [event])[-100:]
        applog.info("self_improve", f"{kind}: {detail}")
        return event

    def _blacklisted(self, params: ParamSet, now: datetime) -> bool:
        expiry = self._blacklist.get(params.fingerprint())
        if not expiry:
            return False
        try:
            return datetime.fromisoformat(expiry) > now
        except ValueError:
            return False

    # ---- intake ----
    def on_trade_closed(self, trade: Any, now: datetime | None = None) -> dict[str, Any]:
        """Feed one closed trade to shadows/drift; check promotion/rollback.

        Never raises into the caller by design of the risk-manager wrapper;
        here it simply returns a status dict.
        """
        now = now or datetime.now(UTC)
        result: dict[str, Any] = {"accepted": False}
        if not self.config.enabled:
            return result
        rec = normalize_trade(trade)
        if rec is None:
            return result
        if rec.get("id") and rec["id"] in self._seen_trade_ids:
            result["duplicate"] = True
            return result  # dedupe BEFORE any side effect
        if rec.get("id"):
            self._seen_trade_ids = (self._seen_trade_ids + [rec["id"]])[-2000:]
        result["accepted"] = True
        self.total_trades_seen += 1
        self.trades_since_retune += 1
        self.buffer = (self.buffer + [rec])[-self.config.trade_buffer :] if self.config.trade_buffer > 0 else []
        for shadow in list(self.shadows.values()):
            if self.total_trades_seen > getattr(shadow, "start_after_count", 0):
                shadow.observe(rec, now=now)
        if self._promoted_at_trade_count is not None:
            sim = simulate_trade_r(self.champion, rec)
            self._post_promotion_r.append(sim if sim is not None else 0.0)

        report = self.drift.evaluate(self.buffer, self.champion.expectancy_prior_strength)
        result["drift"] = report.to_dict()
        if report.drifted:
            result["drift_reasons"] = report.reasons

        rollback = self._check_rollback(now)
        if rollback:
            result["rollback"] = rollback
        promotion = self.evaluate_promotions(now)
        if promotion:
            result["promotion"] = promotion
        return result

    def seed_history(self, trades: Iterable[Any]) -> int:
        """Load stored trades into the buffer without shadow-scoring them
        (they are history for the optimizer, not fresh shadow evidence)."""
        def _key(r):
            return r.get("id") or (r.get("ts"), r.get("symbol"), r.get("strategy"), r.get("r"))
        known = {_key(r) for r in self.buffer}
        added = 0
        for trade in trades:
            rec = normalize_trade(trade)
            if rec is not None and _key(rec) not in known:
                known.add(_key(rec))
                self.buffer.append(rec)
                if rec.get("id") and rec["id"] not in self._seen_trade_ids:
                    self._seen_trade_ids.append(rec["id"])
                added += 1
        self._seen_trade_ids = self._seen_trade_ids[-2000:]
        # Top-up: keep the most recent trade_buffer rows chronologically.
        self.buffer = chronological(self.buffer)
        if self.config.trade_buffer > 0:
            self.buffer = self.buffer[-self.config.trade_buffer :]
        else:
            self.buffer = []
        return added

    # ---- retune / challenger creation ----
    def retune_due(self, now: datetime | None = None) -> bool:
        if not self.config.enabled:
            return False
        if self.drift.retune_requested and len(self.buffer) >= self.config.min_train_trades:
            return True
        if self.trades_since_retune >= self.config.retune_every_trades:
            return True
        now = now or datetime.now(UTC)
        if self.last_retune_at is None:
            return len(self.buffer) >= self.config.min_train_trades + self.config.min_oos_trades
        return (now - self.last_retune_at) >= timedelta(hours=self.config.retune_every_hours)

    def maybe_retune(self, now: datetime | None = None, force: bool = False) -> dict[str, Any] | None:
        """Periodic check: optimize, queue postmortem proposals, and spawn
        a challenger shadow if the OOS evidence clears the margin. Returns
        a status dict, or None when not due / not enough data."""
        now = now or datetime.now(UTC)
        if not self.config.enabled or (not force and not self.retune_due(now)):
            return None
        if len(self.buffer) < self.config.min_train_trades + self.config.min_oos_trades:
            return {"status": "insufficient_trades", "buffered": len(self.buffer)}

        self.last_retune_at = now
        self.trades_since_retune = 0
        self.drift.retune_requested = False
        outcome: dict[str, Any] = {"status": "retuned"}

        result = optimize(self.champion, self.buffer, self.config, self.replay_hook)
        if result is not None:
            self.last_optimization = result.to_dict()
            outcome["optimization"] = self.last_optimization
            # =============================================================================
            # [MODIFIED 2026-12-14]: Deduplicate Active Challenger Creation
            # ORIGINAL INTENT: Spawn a shadow challenger whenever optimize() finds OOS edge >= margin.
            # REASON FOR CHANGE: Drift-triggered retunes recreated the exact same challenger every
            # 5-20 minutes in live logs, resetting shadow scoring and spamming challenger_created.
            # SAFE ROLLBACK: Original unconditional _add_shadow call preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if (
            #     result.best.fingerprint() != self.champion.fingerprint()
            #     and result.oos_edge_r >= self.config.promotion_margin_r
            #     and result.n_oos >= self.config.min_oos_trades
            #     and not self._blacklisted(result.best, now)
            # ):
            #     shadow = self._add_shadow(
            #         "challenger", result.best, "challenger", oos_edge_r=result.oos_edge_r, now=now
            #     )
            #     outcome["challenger"] = shadow.summary()
            #     self._event(
            #         "challenger_created",
            #         f"OOS edge {result.oos_edge_r:+.3f}R over {result.n_oos} trades; "
            #         f"diff {result.best.diff(self.champion)} -- shadow scoring started",
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _best_fp = result.best.fingerprint()
            _existing_shadow = next(
                (s for s in self.shadows.values() if s.params.fingerprint() == _best_fp),
                None,
            )
            if (
                _best_fp != self.champion.fingerprint()
                and result.oos_edge_r >= self.config.promotion_margin_r
                and result.n_oos >= self.config.min_oos_trades
                and not self._blacklisted(result.best, now)
            ):
                if _existing_shadow is not None:
                    outcome["challenger"] = _existing_shadow.summary()
                else:
                    shadow = self._add_shadow(
                        "challenger", result.best, "challenger", oos_edge_r=result.oos_edge_r, now=now
                    )
                    outcome["challenger"] = shadow.summary()
                    self._event(
                        "challenger_created",
                        f"OOS edge {result.oos_edge_r:+.3f}R over {result.n_oos} trades; "
                        f"diff {result.best.diff(self.champion)} -- shadow scoring started",
                    )
            # =============================================================================
            else:
                outcome["challenger"] = None
                self._event(
                    "retune_no_challenger",
                    f"best OOS edge {result.oos_edge_r:+.3f}R below margin "
                    f"{self.config.promotion_margin_r:+.3f}R or unchanged/blacklisted",
                )

        # Postmortem proposals (deterministic default, optional LLM hook).
        try:
            proposals = (
                self.llm_hook(self.buffer, self.champion)
                if self.llm_hook is not None
                else deterministic_postmortem(self.buffer, self.champion)
            )
        except Exception as exc:  # noqa: BLE001
            applog.warning("self_improve", f"postmortem hook failed: {exc}")
            proposals = deterministic_postmortem(self.buffer, self.champion)
        _buf_sig = f"{len(self.buffer)}:{self.buffer[-1].get('ts') if self.buffer else ''}"
        known = {(p.title, json.dumps(p.params, sort_keys=True))
                 for p in self.proposals if p.status != "rejected"}
        rejected = {(p.title, json.dumps(p.params, sort_keys=True)): p
                    for p in self.proposals if p.status == "rejected"}
        for proposal in proposals:
            key = (proposal.title, json.dumps(proposal.params, sort_keys=True))
            if key in known:
                continue
            if key in rejected:
                # Identical re-proposal allowed once the buffer changed
                # since rejection (new evidence), not on every retune.
                if rejected[key].evidence.get("buffer_sig") == _buf_sig:
                    continue
                self.proposals.remove(rejected[key])
            # Defence in depth: code/rule proposals can never auto-apply,
            # whatever the hook claimed.
            if proposal.kind != "parameter":
                proposal.requires_human_approval = True
                proposal.status = "awaiting_human"
                proposal.params = None
            self.proposals.append(proposal)
            outcome.setdefault("proposals", []).append(proposal.to_dict())
        self.proposals = self._trim_proposals(self.proposals)

        # Parameter proposals enter shadow only after passing OOS backtest.
        for proposal in list(self.proposals):
            if proposal.kind == "parameter" and proposal.status == "queued" and proposal.params:
                self._shadow_proposal(proposal, now)
        return outcome

    @staticmethod
    def _trim_proposals(proposals: list[Proposal], cap: int = 50) -> list[Proposal]:
        # Never truncate away awaiting_human items (they need a decision).
        human = [p for p in proposals if p.status == "awaiting_human"]
        rest = [p for p in proposals if p.status != "awaiting_human"]
        keep_rest = rest[-(cap - len(human)):] if cap > len(human) else []
        keep_ids = {id(p) for p in human + keep_rest}
        return [p for p in proposals if id(p) in keep_ids]

    def _shadow_proposal(self, proposal: Proposal, now: datetime) -> bool:
        """Gate a parameter proposal through the OOS backtest, then shadow."""
        params = ParamSet.from_dict(proposal.params)
        rows = chronological(self.buffer)
        if len(rows) < self.config.min_oos_trades:
            return False
        oos = rows[-max(self.config.min_oos_trades, len(rows) // 3) :]
        edge = score_params(params, oos).score - score_params(self.champion, oos).score
        proposal.evidence = {**proposal.evidence, "oos_edge_r": round(edge, 4), "n_oos": len(oos)}
        if edge < self.config.promotion_margin_r or self._blacklisted(params, now):
            proposal.evidence = {**proposal.evidence,
                                 "buffer_sig": f"{len(self.buffer)}:{self.buffer[-1].get('ts') if self.buffer else ''}"}
            proposal.status = "rejected"
            self._event("proposal_rejected", f"{proposal.title}: OOS edge {edge:+.3f}R")
            return False
        self._add_shadow(f"proposal:{proposal.id}", params, "proposal",
                         oos_edge_r=round(edge, 4), now=now)
        proposal.status = "shadow"
        self._event("proposal_shadow", f"{proposal.title}: OOS edge {edge:+.3f}R, shadow started")
        return True

    def _add_shadow(self, name: str, params: ParamSet, role: str,
                    oos_edge_r: float | None, now: datetime) -> ShadowVariant:
        existing = self.shadows.get(name)
        if existing is not None and existing.params.fingerprint() == params.fingerprint():
            existing.oos_edge_r = oos_edge_r  # unchanged: keep shadow evidence
            return existing
        # Bound shadow count: drop oldest, protecting champion AND previous
        # (rollback comparison) shadows from eviction.
        while len(self.shadows) >= max(2, self.config.max_shadows) and name not in self.shadows:
            removable = [s for s in self.shadows.values()
                         if s.role not in ("champion", "previous")]
            if not removable:
                break
            oldest = min(removable, key=lambda s: s.created_at)
            del self.shadows[oldest.name]
            if oldest.role == "proposal":  # evicted proposals re-queue
                for p in self.proposals:
                    if f"proposal:{p.id}" == oldest.name and p.status == "shadow":
                        p.status = "queued"
        shadow = ShadowVariant(
            name=name, params=params, role=role,
            created_at=now.isoformat(), oos_edge_r=oos_edge_r,
            start_after_count=self.total_trades_seen,
        )
        self.shadows[name] = shadow
        return shadow

    # ---- promotion / rollback ----
    def evaluate_promotions(self, now: datetime | None = None) -> dict[str, Any] | None:
        """Promote a challenger/proposal shadow iff every gate passes."""
        now = now or datetime.now(UTC)
        if not self.config.auto_promote_allowed:
            return None
        champion_shadow = self._ensure_champion_shadow()
        for shadow in list(self.shadows.values()):
            if shadow.role not in ("challenger", "proposal"):
                continue
            if shadow.oos_edge_r is None or shadow.oos_edge_r < self.config.promotion_margin_r:
                continue
            # Revalidate OOS edge vs the CURRENT champion (it may have
            # changed since this shadow was created).
            if len(self.buffer) >= self.config.min_oos_trades:
                _oos = chronological(self.buffer)[-max(self.config.min_oos_trades, len(self.buffer) // 3):]
                _edge = score_params(shadow.params, _oos).score - score_params(self.champion, _oos).score
                shadow.oos_edge_r = round(_edge, 4)
                if _edge < self.config.promotion_margin_r:
                    continue
            # Compare on the OVERLAPPING window: requiring champion
            # n_seen >= challenger deadlocked forever after a promotion
            # reset the champion shadow (gap never closes).
            window = min(shadow.n_seen, champion_shadow.n_seen,
                         len(shadow.sim_history), len(champion_shadow.sim_history))
            if window < self.config.min_shadow_trades:
                continue
            shadow_edge = shadow.expectancy_last(window) - champion_shadow.expectancy_last(window)
            if shadow_edge < self.config.promotion_margin_r:
                continue
            return self._promote(shadow, now, shadow_edge)
        return None

    def _promote(self, shadow: ShadowVariant, now: datetime, shadow_edge: float) -> dict[str, Any]:
        old = self.champion
        self.previous_champion = old
        self.champion = shadow.params
        # Previous champion keeps shadow-scoring for the rollback comparison.
        self.shadows["previous"] = ShadowVariant(
            name="previous", params=old, role="previous", created_at=now.isoformat()
        )
        del self.shadows[shadow.name]
        self.shadows.pop("champion", None)
        self._ensure_champion_shadow()  # fresh champion shadow from now on
        self._promoted_at_trade_count = self.total_trades_seen
        self._post_promotion_r = []
        for proposal in self.proposals:
            if proposal.status == "shadow" and proposal.params == shadow.params.to_dict():
                proposal.status = "promoted"
        detail = (
            f"promoted {shadow.name}: OOS edge {shadow.oos_edge_r:+.3f}R, "
            f"shadow edge {shadow_edge:+.3f}R over {shadow.n_seen} trades; "
            f"diff {self.champion.diff(old)}"
        )
        self._event("promoted", detail)
        return {"promoted": shadow.name, "detail": detail,
                "champion": self.champion.to_dict(), "previous": old.to_dict()}

    def _check_rollback(self, now: datetime) -> dict[str, Any] | None:
        if self.previous_champion is None or self._promoted_at_trade_count is None:
            return None
        if len(self._post_promotion_r) < self.config.rollback_min_trades:
            return None
        expectancy = statistics.fmean(self._post_promotion_r)
        previous_shadow = self.shadows.get("previous")
        trails_previous = (
            previous_shadow is not None
            and previous_shadow.n_seen >= self.config.rollback_min_trades
            and expectancy < previous_shadow.expectancy_r - self.config.promotion_margin_r
        )
        if expectancy >= self.config.rollback_threshold_r or not trails_previous:
            return None
        bad = self.champion
        self.champion = self.previous_champion
        self.previous_champion = None
        self._promoted_at_trade_count = None
        self._post_promotion_r = []
        self._blacklist[bad.fingerprint()] = (now + timedelta(days=14)).isoformat()
        self.shadows.pop("previous", None)
        self.shadows.pop("champion", None)
        self._ensure_champion_shadow()
        detail = (
            f"rolled back: post-promotion expectancy {expectancy:+.3f}R over "
            f"{self.config.rollback_min_trades}+ trades below "
            f"{self.config.rollback_threshold_r:+.2f}R and trailing previous champion; "
            "parameter set blacklisted 14d"
        )
        self._event("rolled_back", detail)
        return {"rolled_back": True, "detail": detail, "champion": self.champion.to_dict()}

    def apply_drift_prior_adjustment(self) -> float | None:
        """Nudge champion prior strength per the last drift report (bounded).

        This is the one continuous auto-adjustment: it only changes how fast
        expectancy sizing learns, within [5, 100] pseudo-trades.
        """
        report = self.drift.last_report
        if report is None or report.suggested_prior_strength is None:
            return None
        # Rate-limit: at most once per 5 newly-seen episodes; repeated
        # periodic checks with no new trades must not keep nudging.
        if self._last_prior_adjust_at_count is not None and \
                self.total_trades_seen - self._last_prior_adjust_at_count < 5:
            return self.champion.expectancy_prior_strength
        self._last_prior_adjust_at_count = self.total_trades_seen
        new_value = ParamSet.from_dict(
            {**self.champion.to_dict(), "expectancy_prior_strength": report.suggested_prior_strength}
        ).expectancy_prior_strength
        if abs(new_value - self.champion.expectancy_prior_strength) > 0.01:
            self.champion = ParamSet.from_dict(
                {**self.champion.to_dict(), "expectancy_prior_strength": new_value}
            )
            self._ensure_champion_shadow()
            self._event("prior_adjusted", f"expectancy prior strength -> {new_value:.1f}")
        return self.champion.expectancy_prior_strength

    # ---- status / persistence ----
    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "mode": self.config.mode,
            "auto_promote_allowed": self.config.auto_promote_allowed,
            "champion": self.champion.to_dict(),
            "previous_champion": self.previous_champion.to_dict() if self.previous_champion else None,
            "shadows": [s.summary() for s in self.shadows.values()],
            "proposals": [p.to_dict() for p in self.proposals],
            "drift": self.drift.last_report.to_dict() if self.drift.last_report else None,
            "retrain_requested": self.drift.retrain_requested,
            "seen_trade_ids": list(self._seen_trade_ids),
            "buffered_trades": len(self.buffer),
            "total_trades_seen": self.total_trades_seen,
            "trades_since_retune": self.trades_since_retune,
            "last_retune_at": self.last_retune_at.isoformat() if self.last_retune_at else None,
            "last_optimization": self.last_optimization,
            "events": self.events[-20:],
        }

    def to_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "champion": self.champion.to_dict(),
            "previous_champion": self.previous_champion.to_dict() if self.previous_champion else None,
            "shadows": [s.to_state() for s in self.shadows.values()],
            "proposals": [p.to_dict() for p in self.proposals],
            "events": self.events[-50:],
            "buffer": self.buffer[-self.config.trade_buffer :],
            "trades_since_retune": self.trades_since_retune,
            "total_trades_seen": self.total_trades_seen,
            "last_retune_at": self.last_retune_at.isoformat() if self.last_retune_at else None,
            "last_optimization": self.last_optimization,
            "promoted_at_trade_count": self._promoted_at_trade_count,
            "post_promotion_r": self._post_promotion_r[-200:],
            "blacklist": dict(self._blacklist),
            "retrain_requested": self.drift.retrain_requested,
            "seen_trade_ids": list(self._seen_trade_ids),
        }

    def load_state(self, state: Mapping[str, Any] | None) -> None:
        if not isinstance(state, Mapping):
            return
        try:
            # Build EVERYTHING into locals first; assign atomically at the
            # end so corrupt state cannot half-replace a working engine.
            champion = ParamSet.from_dict(state.get("champion"))
            prev = state.get("previous_champion")
            previous = ParamSet.from_dict(prev) if prev else None
            shadows: dict[str, ShadowVariant] = {}
            for raw in state.get("shadows") or []:
                if isinstance(raw, Mapping):
                    shadow = ShadowVariant.from_state(raw)
                    shadows[shadow.name] = shadow
            proposals = []
            for raw_p in state.get("proposals") or []:
                if not isinstance(raw_p, Mapping) or not raw_p.get("id"):
                    continue
                fields = {k: v for k, v in raw_p.items()
                          if k in Proposal.__dataclass_fields__}
                if fields.get("status") not in (
                        "queued", "shadow", "promoted", "rejected", "awaiting_human"):
                    fields["status"] = "queued"
                if not isinstance(fields.get("evidence"), dict):
                    fields["evidence"] = {}
                proposals.append(Proposal(**fields))
            proposals = self._trim_proposals(proposals)
            events = [e for e in (state.get("events") or []) if isinstance(e, dict)][-50:]
            buffer = []
            for row in state.get("buffer") or []:
                if not isinstance(row, Mapping):
                    continue
                r = _f(row.get("r"))
                if r is None:
                    continue  # row without usable R teaches nothing
                clean = dict(row)
                clean["r"] = max(-3.0, min(5.0, r))
                for k in ("peak_r", "mae_r", "quality", "vol_z", "ext_vwap_atr",
                          "decay", "hold_minutes", "capture_ratio", "ml_probability"):
                    if clean.get(k) is not None:
                        clean[k] = _f(clean[k])
                if not isinstance(clean.get("features"), dict):
                    clean["features"] = {}
                buffer.append(clean)
            buffer = buffer[-self.config.trade_buffer:] if self.config.trade_buffer > 0 else []
            trades_since = max(0, int(state.get("trades_since_retune") or 0))
            total_seen = max(0, int(state.get("total_trades_seen") or 0))
            last = state.get("last_retune_at")
            last_retune = datetime.fromisoformat(last) if last else None
            last_opt = state.get("last_optimization")
            promoted_at = state.get("promoted_at_trade_count")
            promoted_at = int(promoted_at) if promoted_at is not None else None
            post_r = [v for v in (_f(x) for x in (state.get("post_promotion_r") or []))
                      if v is not None][-200:]
            blacklist = {str(k): str(v) for k, v in (state.get("blacklist") or {}).items()}
            seen_ids = [str(x) for x in (state.get("seen_trade_ids") or [])][-2000:]
            retrain = bool(state.get("retrain_requested"))
        except Exception as exc:  # noqa: BLE001 - corrupt state must not block trading
            applog.warning("self_improve", f"ignoring corrupt self-improve state: {exc}")
            return
        self.champion = champion
        self.previous_champion = previous
        self.shadows = shadows
        self._ensure_champion_shadow()
        self.proposals = proposals
        self.events = events
        self.buffer = buffer
        self.trades_since_retune = trades_since
        self.total_trades_seen = total_seen
        self.last_retune_at = last_retune
        self.last_optimization = last_opt if isinstance(last_opt, dict) else None
        self._promoted_at_trade_count = promoted_at
        self._post_promotion_r = post_r
        self._blacklist = blacklist
        self._seen_trade_ids = seen_ids
        self.drift.retrain_requested = retrain
