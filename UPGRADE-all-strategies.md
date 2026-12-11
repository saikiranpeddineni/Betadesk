# All-10-strategies participation upgrade (2026-12-11)

Directive: ALL 10 strategies participate and are made profitable — none
disabled/starved. Weak strategies are fixed and sized down, never zeroed.
Paper mode, dynamic/not restricted. No per-strategy profit guarantee.

Exact 10 (registry/preset): orb, news_breakout, momentum, vwap_reversion,
gap_and_go, bear_momentum, bb_squeeze, rsi2_reversion, trend_pullback,
relative_strength. (`pullback_rearm` in the DB forensic is a legacy trade
label, not a strategy.)

## What changed
- Preset: all 10 enabled with forensic params; `enabled_by_default=True`
  for gap_and_go/bear_momentum/vwap_reversion too.
- Engine no longer overrides every strategy's entry window to 09:30-15:58.
- Weak-strategy fixes: min R:R geometry gate in risk (weak 1.8, others
  1.4-1.5, target vs effective stop); rsi2 target from actual stop distance
  + 10:00-14:30 window + no dip-buy in TREND_DOWN; trend_pullback max stop
  1.75 ATR + er20 0.30/wick 0.20; RS longs need VWAP reclaim + RS>0.85 +
  vol_z>=1.5 (shorts unchanged); bb shorts need vol_z>=1.5 + below VWAP,
  longs above VWAP, 30m after open; vwap_reversion preset geometry fixed
  (min_target 1.5 ATR / stop 1.0, shorts 2.0 ATR).
- Anti-starvation allocation (`app/core/participation.py`): expectancy-
  weighted sizing, exploration floor 0.30x, cap 1.6x, probe bonus (2
  reserved daily submissions/strategy), catch-up bonus, crowding trim.
  Per-strategy daily soft cap (35% of daily trades) + reserved probe slots:
  a dominant strategy (ORB) yields only while active peers owe probes;
  cap yields entirely when peers are idle. Per-strategy heat >40% of open
  stop-risk halves size (soft) under the same condition.
- Conflict resolution: score = learned expectancy x setup quality
  (confidence/ML/regime/vol/VWAP), not fixed confidence. Suppressed signals
  go to a ShadowBook: virtual stop/target resolution feeds participation
  shadow counters + expectancy learning.
- Telemetry: per-strategy signals/submitted/filled/closed/P&L/expectancy/
  suppressed/shadow/gate-rejection counts, persisted in risk_state, exposed
  in risk.status() and engine.status() (`participation`, `shadow`,
  `strategies_enabled`). Starvation warning after 3 sessions with no trades
  for an enabled strategy, with top gate-rejection reasons.
- Tunable-params registry with bounds per strategy, exposed as
  `tunable_params` in risk.status() for the self-tuning loop.

## Deferred / notes
- Sai must sync/reset DB settings from the preset (DB overrides preset);
  a stale DB can still disable strategies until synced.
- Shadow outcomes feed expectancy at full weight; consider fractional
  weight after paper evidence.
- Test runs can overwrite `active_settings.json` via preset export
  (pre-existing hazard) — check `git diff` on that file after test runs.
- Judge in paper by per-strategy participation + episode expectancy over
  3-4 weeks; priors can decay. No profitability guarantee.
