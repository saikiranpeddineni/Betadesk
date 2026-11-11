# Project: BetaDesk Quantitative Trading Platform Hardening

## Overview
Institutional-grade hardening of BetaDesk trading platform across execution, risk, market regime, scanner, portfolio tracking, and ML pipelines on branch `feature/2026-10-26-macro-gate-fixes`.

## Architecture
- **Execution & Engine**: `backend/app/core/engine.py`, `backend/app/config.py`
  - High-frequency event loop, minute bar evaluation, breakeven arming, trailing stops, EOD quiescence flatten sequence.
- **Market Regime**: `backend/app/ai/regime.py`
  - SPY and QQQ macro tape tracking, VWAP waterfall dump detection, concordance gating for breakout entries.
- **Scanner & Universe**: `backend/app/core/scanner.py`
  - Multi-stage universe filter, institutional $5M+ ADV liquidity floor, real-time premarket quote freshness verification.
- **Portfolio Tracking & Broker Bridge**: `backend/app/portfolio/tracker.py`, `backend/app/brokers/`
  - Fill ingestion, strategy provenance prefix decoding (`s_<strat>_...`), `alphadesk.db` attribution, partial fill order state tracking and stop replacement sizing.
- **ML Pipeline & Calibration**: `backend/app/strategies/pipeline.py`, `backend/app/ai/model.py`, `backend/app/ai/features.py`
  - Indicator warmup deterministic price/VWAP confirmation, bounded logistic probability calibration under high volatility.
- **Concurrency & Logging**: `backend/app/core/engine.py`, `backend/app/core/logging.py`
  - Bounded semaphore concurrent symbol evaluation, bounded LLM call timeouts, non-blocking asynchronous disk logging (`QueueHandler`/`QueueListener`).

## Feature Inventory
| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | R1: Winner Clipping & Runner Breathing Room | Calibrate `BOT_BE_ARM_R` to 1.35R (1.25R–1.50R) and decouple runner breathing room with 1.5R buffer to survive 1-min 0.35R pullbacks | M1 | Survey 1 |
| 2 | R4: EOD Flatten Quiescence Window | Deterministic Cancel-Before-Close quiescence window at 15:57 ET (cancel open legs, await cancellation confirmation, drain fills, close residual positions) | M1 | Survey 1 |
| 3 | R2: Macro Tape Concordance Gate | Track SPY and QQQ waterfall dumps (`below VWAP` and `Regime.TREND_DOWN`); gate long breakout entries unless RVOL >= 2.5x and sector breadth supports | M2 | Survey 2 |
| 4 | R5: Scanner Universe Focus & Quote Freshness | Enforce $5M+ ADV floor in candidate selection; verify premarket quote freshness and reject stale bars; fix latent discovery NameErrors | M3 | Survey 2 |
| 5 | R3: Portfolio Tracker Provenance & Partial Fills | Pass `client_order_id` in Fill, decode multi-word strategy names (`bear_momentum`, `gap_and_go`) into `TradeRecord.strategy`; size trailing stop replacements to remaining `pos.qty` on partial fills | M4 | Survey 3 |
| 6 | R6: Warmup Signal Confirmation & ML Calibration | Require deterministic price & VWAP confirmation during 30-bar indicator warmup; apply bounded logistic calibration / Platt scaling under high volatility | M5 | Survey 3 |
| 7 | R7: Monolith Concurrency & Performance Hardening | Concurrent minute bar evaluations via `asyncio.Semaphore(8)`, bounded 3.0s timeouts on remote Gemini calls, non-blocking async buffered disk logging | M6 | Survey 1 |
| 8 | E2E & Integration Validation | Comprehensive 4-tier opaque-box test suite, regression suite (all 233+ tests), frontend build (0 errors), invariant audit | M7 | All / Sentinel |

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | Core Engine Breathing Room & EOD Quiescence | `engine.py`, `config.py` (R1, R4) | none | PLANNED |
| M2 | Market Regime & Macro Tape Concordance Gate | `regime.py`, `engine.py` (R2) | none | PLANNED |
| M3 | Scanner Universe ADV Liquidity & Quote Freshness | `scanner.py` (R5) | none | PLANNED |
| M4 | Portfolio Tracker Provenance & Partial Fill Fix | `tracker.py`, `brokers/`, `engine.py` (R3) | none | PLANNED |
| M5 | Warmup Signal Confirmation & ML Calibration | `pipeline.py`, `model.py` (R6) | none | PLANNED |
| M6 | Monolith Concurrency & Async Logging Hardening | `engine.py`, `logging.py` (R7) | M1, M2 | PLANNED |
| M7 | Final E2E Suite & Adversarial Hardening | E2E Suite, 233+ test suite, frontend build, invariant audit | M1-M6, Test Track | PLANNED |

## Interface Contracts

### M2 ↔ M1/M6 (Macro Tape Concordance Gate)
- Method: `DynamicMarketRegimeEngine.is_macro_waterfall_dump(spy_df: Optional[pd.DataFrame], qqq_df: Optional[pd.DataFrame]) -> bool`
- In `engine.py:2080`: Extract both `SPY` and `QQQ` 1-minute frames from `self.data.frame(sym, "1Min", limit=10)`.
- In `engine.py:2920` (`_handle_entries`):
  ```python
  if sig.action == SignalAction.ENTER_LONG and sig.strategy in BREAKOUT_STRATEGIES:
      if self.regime_engine.is_macro_waterfall_dump(spy_df, qqq_df):
          if not (rvol >= 2.5 and sector_breadth_bullish):
              # Gate entry
  ```

### M4 ↔ M1/Brokers (Fill Provenance & Partial Fills)
- In `backend/app/brokers/base.py`:
  `Fill(..., client_order_id: str = "")`
- In `backend/app/portfolio/tracker.py`:
  `decode_strategy_from_client_order_id(client_order_id: str) -> Optional[str]`
  Supports `s_<strategy_name>_<uuid>` where `<strategy_name>` can contain underscores (e.g. `bear_momentum`).
- In `backend/app/core/engine.py` (`_ratchet_trails` and `_handle_fill`):
  Order status remains `PARTIALLY_FILLED` until cumulative `filled_qty >= order.qty`. Trailing stop replacement submits `pos.qty`.

### M5 ↔ M6 (Warmup & ML Model Calibration)
- In `backend/app/strategies/pipeline.py`:
  `is_warmup: bool = (features is None or len(df) < 30)`
  During warmup, require `(close >= vwap and close >= open)` for Long, `(close <= vwap and close <= open)` for Short.
- In `backend/app/ai/model.py`:
  `calibrate_probability(raw_prob: float, atr_pct: float, vol_z: float) -> float`
  Damps probabilities toward 0.50 when `atr_pct > 2.5` or `vol_z > 2.0`.

## Code Layout & Ownership
- `backend/app/core/engine.py` — Owned sequentially by M1, M2, M4, M6
- `backend/app/config.py` — Owned by M1
- `backend/app/ai/regime.py` — Owned by M2
- `backend/app/core/scanner.py` — Owned by M3
- `backend/app/portfolio/tracker.py` — Owned by M4
- `backend/app/brokers/base.py`, `brokers/alpaca.py`, `brokers/paper.py` — Owned by M4
- `backend/app/strategies/pipeline.py` — Owned by M5
- `backend/app/ai/model.py` — Owned by M5
- `backend/app/core/logging.py` — Owned by M6
- `backend/tests/` — Test files owned by respective milestone workers & E2E Test Writer

## Non-Negotiable Operational & Invariant Constraints
1. **NO DAILY LOSS SESSION HALT**: Strictly DO NOT re-add the removed daily session loss halt (`daily_halted`) in `core/engine.py` or `risk/manager.py`.
2. **GIT POLICY**: Work exclusively on branch `feature/2026-10-26-macro-gate-fixes`. NEVER commit directly to `master` or merge without explicit approval.
3. **CODE MODIFICATION & COMMENT PRESERVATION POLICY**: NEVER delete old code. Always comment out replaced code in place with standard structured header comments (`ORIGINAL INTENT`, `REASON FOR CHANGE`, `SAFE ROLLBACK`).
4. **ZERO TEST REGRESSIONS**: All 233 existing passing tests in `backend/tests/` must remain 100% passing.
5. **BUILD INTEGRITY**: `npm run build` in `frontend/` must compile with 0 TypeScript/Vite errors.
