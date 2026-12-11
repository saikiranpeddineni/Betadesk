# Safe self-improvement loop

The bot tunes itself — inside a bounded parameter space, with
out-of-sample and shadow evidence, automatic rollback, and a hard rule
that **code-level changes are never auto-applied**.

> Nothing here guarantees profitability. The main failure mode is
> overfitting stored trades; every gate below exists to fight that.
> Paper-test any promoted champion before trusting it live.

## How the loop works

```
closed trade ──► shadow variants (virtual P&L, never traded)
             └─► drift monitor (expectancy / win-rate / capture / PSI)
                          │ drift or cadence (50 trades / 24h)
                          ▼
        optimizer: deterministic search over bounded params
          rank on training slice (70%) with R simulator
          validate top-10 on held-out slice (30%) + walk-forward folds
                          │ OOS edge ≥ margin (0.05R) & ≥ 40 OOS trades
                          ▼
        challenger shadow scores fresh trades (≥ 30)
                          │ shadow edge ≥ margin vs champion, same window
                          ▼
        auto-promote (paper/demo; live only with explicit opt-in)
                          │ post-promotion expectancy < −0.15R over ≥ 25
                          │ trades and trailing previous champion
                          ▼
        auto-rollback + 14-day blacklist of that parameter set
```

Postmortem proposals run alongside: a deterministic review of the worst
trades queues parameter proposals (same OOS + shadow gates before any
promotion) and code/rule proposals flagged
`requires_human_approval=True` that are **never** auto-applied. An
optional LLM hook may generate proposals; the engine force-flags any
non-parameter proposal for human approval regardless of what the hook
claims.

## What auto-upgrades vs what needs Sai's approval

| Change | Auto? | Gate |
|---|---|---|
| Bounded parameters (table below) in **paper/demo** | Yes | OOS edge + shadow edge + min trades, then rollback watch |
| Bounded parameters in **live** | **No** (shadow-only) | Set `SELF_IMPROVE_AUTO_PROMOTE_LIVE=true` to opt in |
| Expectancy prior strength nudge on drift | Yes | Bounded [5, 100]; only changes learning speed |
| ML model promotion | Via `MLRetrainer` hook | OOS AUC margin + Brier tolerance; previous model retained |
| Strategy entry logic, risk rules, any code | **Never** | Queued as `awaiting_human` proposals |
| Risk limits (heat caps, daily loss, sizing %) | **Never** | Not in the parameter space at all |

## Bounded parameter space

Defaults reproduce current live behaviour; the loop is inert until a
challenger earns promotion.

| Parameter | Bounds | Default | Applied where |
|---|---|---|---|
| `quality_threshold` | 0.40–1.10 | 0.40 | Risk sizing: below-threshold setups derisked ×0.6, never banned |
| `orb_min_vol_z` | 0–2.5 | 1.0 | ORB strategy `min_vol_z` |
| `orb_max_ext_vwap_atr` | 1.0–4.0 | 2.5 | ORB `max_ext_vwap_atr(_long)` |
| `harvest_giveback_peak_r` | 0.30–1.50 | 0.50 | `peak.harvest_action` |
| `harvest_giveback_frac` | 0.25–0.75 | 0.50 | `peak.harvest_action` |
| `harvest_decay_harvest` | 0.50–0.95 | 0.75 | `peak.harvest_action` |
| `scratch_minutes` | 5–45 | 15 | `peak.harvest_action` |
| `scratch_peak_r` | 0.10–0.60 | 0.25 | `peak.harvest_action` |
| `scratch_exit_r` | −0.60–−0.10 | −0.30 | Simulator only (exit modelling) |
| `expectancy_prior_strength` | 5–100 | 25 | `ExpectancyTracker.prior_weight` |

## The R simulator (and its limits)

`simulate_trade_r` replays a stored trade counterfactually: quality/ORB
filters can *remove* it, harvest banks a tranche at the giveback trigger
(runner keeps the realised outcome), scratch exits are blended 50/50
with the realised R, and sizing is proxied from the stored quality
multiplier shrunk by prior strength. Unknown telemetry never filters a
trade out.

Limits, honestly: filters only see trades that were taken (selection
effect), peak-R exit modelling is approximate, and aggressive parameters
can look better in simulation than live. Defences: training/OOS split,
walk-forward folds, a distance-from-champion complexity penalty, the
promotion margin, fresh shadow evidence, and rollback. An optional
`replay_hook` lets a full bar-replay backtester score candidates
alongside the simulator.

## Drift / regime detection

Recent window (40 trades) vs the window before it: expectancy, win rate,
capture ratio, and per-feature PSI / mean-shift (quality, ML
probability, vol_z, VWAP extension, plus any stored `features`).
Drift raises retune + ML-retrain flags and weakens the expectancy prior
(trust fresh evidence faster); stability relaxes it back toward 25.
Nothing is banned on drift.

## ML retraining hook

`app.ai.retrain.MLRetrainer` — the safe alternative to
`SignalModel.train` (which overwrites the live model in place):

- Strict **time-based split** (never shuffled).
- Challenger (sklearn HistGradientBoosting, numpy logistic fallback)
  vs incumbent on the held-out slice: **AUC, Brier, calibration error**.
- Promote only if AUC improves by margin (0.01) and Brier does not
  worsen beyond tolerance (0.01); previous model retained for
  `rollback()`, and `save()` keeps `.prev` file backups.
- `due()` scheduling gate: cadence (7d) + new samples (200), or drift
  flag from the loop with half the new-sample requirement.
- `telemetry_dataset()` builds (X, y, ts) from stored trade records.

The caller runs retraining off the trading tick (e.g. after close) and
applies a promoted model to the live pipeline.

## Configuration

Risk config / preset / env (defaults shown):

```json
"self_improve_enabled": true,
"self_improve_auto_promote_paper": true,
"self_improve_auto_promote_live": false,
"self_improve_promotion_margin_r": 0.05,
"self_improve_min_oos_trades": 40,
"self_improve_min_shadow_trades": 30,
"self_improve_rollback_threshold_r": -0.15,
"self_improve_retune_every_trades": 50,
"self_improve_retune_every_hours": 24.0
```

Env equivalents: `SELF_IMPROVE_ENABLED`, `SELF_IMPROVE_AUTO_PROMOTE_LIVE`,
etc. Flag changes apply live via the risk-config setter; champion,
shadows and history are preserved.

## Wiring & persistence

- `RiskManager.on_trade_closed` feeds shadows + drift (wrapped so a
  learning bug can never break trade closing).
- `RiskManager.self_improve_periodic_check` is called by the engine
  every 60 ticks; the heavy retune runs only when due.
- Engine seeds the optimizer buffer from stored trades on startup
  (history only, not shadow evidence) and applies champion ORB params
  when the champion changes (inert at defaults, so manual ORB settings
  are not stomped).
- State (champion, previous, shadows, proposals, events, trade buffer,
  blacklist) is JSON inside the existing `risk_state` setting and
  survives restarts/sessions. `engine.status()["self_improve"]` exposes
  champion, shadows, proposals, drift and recent events.

## Deferred / not yet wired

- ML retraining is a hook, not yet scheduled by the engine (needs a
  feature/telemetry store decision: trade records currently carry
  decision telemetry but not full feature vectors at entry).
- Backtest replay hook exists; the bar-replay backtester is not yet
  plugged into candidate scoring.
- No UI panel yet; status is available via the engine status payload
  and logs (`self_improve` source).

## No-halt dynamic risk appetite (2026-12-11)

Sai's directive: *"I don't need any halts. Bot shouldn't stop trading at
any point. It should dynamically decide what to trade."*

There are no automatic halts anymore. Daily loss, drawdown, losing
streaks (global / strategy / symbol), former cooldown and quarantine
windows, symbol daily P&L/loss/trade counts, profit-target/giveback
protection, time-of-day windows (opening, midday, late session), regime
quarantine, midday chop, correlated-entry bursts and nominal capacity
overflow (open positions, trades/day, portfolio/same-direction heat,
sector count, unresolved losing positions, allocation crowding) all feed
one continuous **risk-appetite multiplier** in
`RiskManager.appetite_breakdown()` plus soft-capacity pressure factors.
Size scales down toward `risk_appetite_floor` (0.30x) under stress —
never to zero — overflow capacity is reserved for top-expectancy setups
(confidence >= `soft_capacity_min_confidence` or learned quality >= 1.0),
and the expectancy engine shifts allocation toward currently-best
strategy x direction x time buckets. Appetite recovers automatically as
P&L/expectancy improves; `check_halts()` only updates the snapshot and
always returns `None`.

The only hard stops left are mechanical: market closed (including
premarket when disabled), the EOD flatten window (day-trading mandate —
kept; revisit with Sai if overnight holding is ever wanted),
exchange-halted / non-shortable symbols, broker-rejection cooldown for
that symbol, insufficient buying power, unhedged-position emergency
protection, PDT law on small live accounts, and Sai's manual kill switch
(`RiskManager.set_manual_kill_switch`). Legacy persisted automatic halts
are ignored on restore so a stopped bot can never resurrect.

Risk note: with no daily-loss/drawdown halt, a bad day now bleeds at
floor size instead of stopping. The floor, expectancy learning and
peak harvesting are the protection; paper-test and watch episode
expectancy, Monday/ORB-long P&L and capture ratio before any live size.

### EOD flatten + shadow overnight sleeve

Sai confirmed closing everything at market close. At EOD flatten,
strong winners (cur_r >= 1R) are recorded by
`core/overnight_shadow.py` as hypothetical overnight candidates and
scored next session (next-open proxy, next-day last, overnight MFE/MAE,
all incremental R vs the flatten exit), persisted in DB settings and
exposed in engine status as `overnight_shadow`. No position is ever held
overnight; the data exists so a future overnight sleeve can be judged
on evidence (promotion would still need Sai's approval, like any
code/rule change).
