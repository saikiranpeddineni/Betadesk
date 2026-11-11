# Original User Request

## Initial Request — 2026-11-11T13:32:56Z

Evolve and harden the existing BetaDesk quantitative trading platform in `c:\Users\peddi\Desktop\Bots\Betadesk` into an institutional-grade, risk-controlled, adaptive trading system for US equities and ETFs, resolving all remaining audited defects without regressions.

Working directory: c:\Users\peddi\Desktop\Bots\Betadesk
Integrity mode: development

## Non-Negotiable Operational & Invariant Constraints
1. **NO DAILY LOSS SESSION HALT**: Strictly DO NOT re-add the removed daily session loss halt (`daily_halted`) in `core/engine.py` or `risk/manager.py`. The user has explicitly banned this halt.
2. **GIT POLICY**: Work exclusively on branch `feature/2026-10-26-macro-gate-fixes`. NEVER commit directly to `master` or merge without explicit approval.
3. **CODE MODIFICATION & COMMENT PRESERVATION POLICY**: NEVER delete old code. Always comment out replaced code in place with standard structured header comments (`ORIGINAL INTENT`, `REASON FOR CHANGE`, `SAFE ROLLBACK`).
4. **ZERO TEST REGRESSIONS**: All 233 existing passing tests in `backend/tests/` must remain 100% passing. Any new behavior must be covered with targeted unit tests.
5. **BUILD INTEGRITY**: `npm run build` in `frontend/` must compile with 0 TypeScript/Vite errors.

## Requirements

### R1. Winner Clipping & Runner Breathing Room
In `backend/app/core/engine.py`, eliminate premature breakeven clipping and winner strangulation below 1.5R.
Calibrate `BOT_BE_ARM_R` (and the underlying `_protect_open_winners` breakeven arm logic) from 0.80R to at least 1.25R–1.50R, and decouple runner breathing room so normal 1-minute 0.35R pullbacks do not choke runners before reaching 2R–5R targets.

### R2. Symbol vs. Macro Tape Concordance Gate
In `backend/app/ai/regime.py` and `backend/app/core/engine.py`, resolve the symbol vs. tape directional disconnect.
When broad market SPY/QQQ is in an active waterfall dump (below VWAP and `Regime.TREND_DOWN`), gate individual long breakout signals that show transient 1-minute upward wicks unless relative volume exceeds 2.5x and sector breadth supports the move.

### R3. Portfolio Tracker Provenance & Partial Fill Desynchronization Protection
In `backend/app/portfolio/tracker.py`, ensure fills with `client_order_id` prefixes (`s_<strat>_...`) are decoded and accurately attributed to the initiating strategy in `alphadesk.db`.
In `backend/app/core/engine.py` (`_ratchet_trails` and stop replacement), ensure that if a bracket order partially fills, trailing stop replacement submits for the remaining position quantity (`pos.qty`) rather than the original order quantity.

### R4. EOD Flatten Quiescence Window
In `backend/app/core/engine.py`, harden the 15:57 ET market close flatten sequence.
Cancel open bracket/OTO legs first, await cancellation confirmation (quiescence), and only then dispatch market close orders for residual positions to eliminate race conditions and residual flipped overnight positions.

### R5. Scanner Universe Focus & Stale Mover Freshness
In `backend/app/core/scanner.py`, enforce an institutional $5M+ average daily dollar volume (ADV) liquidity floor on selected candidates to eliminate illiquid secondary small-caps with wide bid-ask spreads.
Ensure fallback mover discovery verifies real-time premarket quote freshness and rejects stale historical bars.

### R6. Warmup Signal Confirmation & ML Probability Calibration
In `backend/app/strategies/pipeline.py`, ensure that during the initial 30-bar indicator warmup period (when features contain NaNs), signals require deterministic price and VWAP confirmation rather than automatically passing on default 0.5 probability.
In `backend/app/ai/model.py`, calibrate LightGBM classifier probabilities using Platt scaling or bounded logistic calibration under high volatility.

### R7. Monolith Concurrency & Performance Hardening
In `backend/app/core/engine.py`, dispatch multi-symbol bar evaluations at minute boundaries concurrently with bounded timeout so remote Gemini latency never stalls the tick loop.
Ensure disk logger writes in high-frequency event loops are non-blocking or asynchronously buffered.

## Acceptance Criteria

### Test & Execution Quality
- [ ] `pytest -q` passes with 233+ tests passing (0 failures, 100% pass rate).
- [ ] `npm run build --prefix frontend` builds `dist/` cleanly in under 5 seconds with 0 TypeScript errors.
- [ ] Working tree status remains on `feature/2026-10-26-macro-gate-fixes`.
- [ ] No occurrences of `daily_halted` or session loss halts re-introduced.
- [ ] Every modified Python file complies with the Code Modification & Comment Preservation Policy (old code commented out with structured headers).
