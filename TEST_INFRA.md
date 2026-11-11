# BetaDesk E2E Opaque-Box Testing Infrastructure

## 1. Testing Philosophy & Architecture

BetaDesk is an institutional-grade, risk-controlled algorithmic trading platform for US equities and ETFs. The test infrastructure adheres to a strict **Opaque-Box Testing** paradigm:
- **Specification-Driven**: Tests are designed strictly from requirements in `PROJECT.md` and `ORIGINAL_REQUEST.md`, without coupling to internal private implementation details or transient variables.
- **Contractual Invariance**: Every test asserts observable system behavior across public component boundaries (order generation, risk decisions, regime classification, portfolio ledger entries, and broker execution).
- **Adversarial & Fault-Tolerant**: The system is validated against corrupt data, extreme volatility spikes, network timeouts, partial fills, illiquid instruments, and market-close edge states.
- **Zero Regression Invariant**: The existing 233 baseline unit/component tests in `backend/tests/` must remain 100% passing at all times.

---

## 2. Test Architecture & Directory Layout

The testing system is built on `pytest` and `pytest-asyncio`, organized across two parallel layers:

```
c:\Users\peddi\Desktop\Bots\Betadesk\
├── TEST_INFRA.md                       # This document: Architecture & Coverage Matrix
├── TEST_READY.md                       # Test Readiness, Test Runner commands & Test Matrix Status
├── backend/
│   └── tests/
│       ├── conftest.py                 # Shared fixtures (make_bars, clocks, risk_config)
│       ├── test_*.py                   # 233 existing baseline unit and regression tests
│       └── test_e2e_opaque_suite.py    # 4-Tier Opaque-Box E2E Specification Test Suite
```

All test cases in `test_e2e_opaque_suite.py` are isolated, self-contained, and deterministic. No live broker accounts or paid APIs are touched; all simulated fixtures use synthetic and historical bar frames.

---

## 3. Four-Tier Test Taxonomy

The test suite is structured into four distinct verification tiers:

### Tier 1: Feature Coverage (>=5 test cases per feature)
Verifies the nominal functional behavior (happy path and primary operational contract) for each feature:
- **R1: Winner Clipping & Runner Breathing Room**:
  1. Breakeven does not prematurely arm below 1.25R.
  2. Trailing stop ratchets to lock baseline profit at/above 1.35R.
  3. Decoupled runner allows 0.35R 1-minute pullbacks without choking.
  4. Multi-rung ladder progression (1R, 2R, 3R, 5R milestones).
  5. Fallback arm calibration when runtime environment overrides are present.
- **R2: Symbol vs. Macro Tape Concordance Gate**:
  1. Active SPY/QQQ waterfall dump (`below VWAP` and `Regime.TREND_DOWN`) gates long breakout.
  2. Exception allowed when relative volume (RVOL) >= 2.5x with sector breadth confirmation.
  3. Non-breakout strategies (e.g. bear_momentum, mean reversion) permitted during waterfall dump.
  4. Concordance gate allows long breakouts in neutral or bull market regimes.
  5. Watchlist breadth correctly overrides empty or offline index feeds defensively.
- **R3: Portfolio Tracker Provenance & Partial Fill Desynchronization Protection**:
  1. Fill `client_order_id` with strategy prefix `s_<strat>_<uuid>` accurately attributed to initiating strategy.
  2. Multi-word strategy names with underscores (e.g. `bear_momentum`, `gap_and_go`) parsed correctly.
  3. Trailing stop replacement on partial fill sizes order to `pos.qty` rather than original order qty.
  4. Partial fill updates order status to `PARTIALLY_FILLED` without closing round trip prematurely.
  5. Successive partial fills at the same exit price consolidate into a coherent `TradeRecord`.
- **R4: EOD Flatten Quiescence Window**:
  1. Triggering flatten sequence at 15:57 ET cancels resting open legs first.
  2. Quiescence pause waits for resting leg cancellation before dispatching position close orders.
  3. Market close orders dispatch only for residual open position quantity.
  4. Overnight flip race condition eliminated by sequential cancel-await-flatten.
  5. Retry mechanism succeeds on transient broker cancel exceptions.
- **R5: Scanner Universe Focus & Stale Mover Freshness**:
  1. Candidate selection enforces institutional $5M+ average daily volume (ADV) floor.
  2. Sub-$5M ADV illiquid tickers are rejected even if showing percentage price moves.
  3. Fallback mover discovery validates real-time premarket quote freshness (<45m premarket, <5m regular).
  4. Stale historical bars older than threshold are rejected.
  5. Symbology hygiene filter strips warrants, units, rights, and non-voting preferred shares.
- **R6: Warmup Signal Confirmation & ML Probability Calibration**:
  1. Indicator warmup (<30 bars or NaN features) gates unconfirmed long entries.
  2. Warmup long signals require deterministic price and VWAP confirmation (`close >= vwap and close >= open`).
  3. Warmup short signals require deterministic confirmation (`close <= vwap and close <= open`).
  4. Probability calibration applies bounded logistic/Platt damping toward 0.50 under high volatility (`atr_pct > 2.5`).
  5. 3-class model probability normalization prevents downside collapse from inflating long scores.
- **R7: Monolith Concurrency & Performance Hardening**:
  1. Multi-symbol bar evaluations at minute boundaries execute concurrently with `asyncio.Semaphore(8)`.
  2. Remote Gemini / LLM evaluations enforce strict bounded timeouts (3.0s–3.5s).
  3. Timeout in remote call falls back immediately to deterministic quant council without stalling tick loop.
  4. Disk logging uses non-blocking buffered queues preventing I/O stalls in high-frequency event loops.
  5. Burst tick evaluations across large watchlists complete within the 60-second minute bar window.

### Tier 2: Boundary & Corner Cases (>=5 test cases per feature)
Validates extreme boundary inputs, mathematical limits, and zero-state conditions:
- **R1**: Exact 0.0R PnL, exactly 1.25R/1.35R threshold boundary, extreme >10R parabolic runner, zero-quantity lot, negative excursion.
- **R2**: Empty SPY/QQQ dataframes, single-bar NaN frames, exact 2.49x vs 2.50x RVOL boundary, 50/50 sector breadth tie, missing high/low/volume columns.
- **R3**: Malformed `client_order_id` (empty, missing prefix, corrupt UUID), exact 0 residual qty, cumulative partial fill matching order qty exactly, rapid out-of-order fills, unknown strategy tag.
- **R4**: Zero open positions during 15:57 window, broker cancel failure exception, immediate fill during quiescence sleep, premarket early close session, duplicate flatten calls in same session.
- **R5**: Exactly $5.0M ADV boundary ($4.999M vs $5.001M), zero-volume bars, timestamp precisely at premarket boundary (09:29:59 vs 09:30:00), symbols with dot classes (BRK.B vs BRK.W), empty quote map.
- **R6**: Exactly 29 bars vs 30 bars warmup cutoff, all-NaN vs single-NaN feature vectors, extreme volatility (`atr_pct=15.0`, `vol_z=10.0`), extreme low volatility, all zero model probabilities.
- **R7**: Semaphore saturation (>8 concurrent tasks), remote latency exceeding 5.0s, logger ring buffer overflow (1000+ entries), rapid burst ticks (0s delta), instant zero-latency responses.

### Tier 3: Cross-Feature Combinations
Validates realistic interaction bugs between independently designed subsystems:
1. Macro Waterfall Dump + Partial Fill Execution (R2 + R3).
2. Runner Breathing Room + 15:57 EOD Flatten Quiescence (R1 + R4).
3. Scanner ADV Liquidity Floor + Warmup Confirmation Gate (R5 + R6).
4. High Volatility Calibration + Bounded Remote Latency Timeout (R6 + R7).
5. Macro Dump Gating + Illiquid Mover Discovery Rejection (R2 + R5).
6. Partial Fill Sizing + Trailing Ladder Ratchet Protection (R1 + R3).
7. EOD Quiescence Flatten + Concurrent Symbol Minute Boundary (R4 + R7).
8. Warmup Deterministic Confirmation + Macro Regime Concordance (R2 + R6).

### Tier 4: Real-World Application Scenarios
Simulates complete multi-hour end-to-end trading session lifecycles:
1. **Scenario 1: Opening Bell Momentum Runner Session**:
   Scanner injects high-ADV runner -> Warmup bar confirmation -> Entry fill with provenance -> Trade climbs to +2.5R -> Breathing room tolerates 0.35R pullback -> EOD quiescence flattens runner at 15:57 ET.
2. **Scenario 2: Macro Market Waterfall Panic Session**:
   SPY and QQQ drop below VWAP in severe trend down -> Breakout entries gated -> Bear momentum short signals approved with high RVOL -> Portfolio tracks exact strategy provenance.
3. **Scenario 3: Volatile Earnings Gap & Premarket Scanner Lifecycle**:
   Premarket scanner discovers mover with freshness check -> ML model dampens probability under high ATR volatility -> Bounded 3.5s timeout prevents tick stall -> Sized safely.
4. **Scenario 4: Multi-Symbol Scaled Partial Fill & Ladder Harvest**:
   Simultaneous order fills across multiple symbols -> Partial fill bracket stop resized to `pos.qty` -> Multi-rung ladder executes harvests at 1R and 2R -> Clean database attribution.

---

## 4. Feature Coverage Matrix

| Feature ID | Scope | Tier 1 (Coverage) | Tier 2 (Boundary) | Tier 3 (Cross-Feature) | Tier 4 (E2E Scenario) | Total Tests |
|:---|:---|:---:|:---:|:---:|:---:|:---:|
| **R1** | Winner Clipping & Runner Breathing | 5 | 5 | 3 | 2 | 15 |
| **R2** | Macro Tape Concordance Gate | 5 | 5 | 3 | 2 | 15 |
| **R3** | Fill Provenance & Partial Fill Stop Sizing | 5 | 5 | 3 | 2 | 15 |
| **R4** | EOD Flatten Quiescence Window | 5 | 5 | 2 | 2 | 14 |
| **R5** | Scanner ADV Floor & Premarket Freshness | 5 | 5 | 2 | 2 | 14 |
| **R6** | Warmup Confirmation & ML Calibration | 5 | 5 | 3 | 2 | 15 |
| **R7** | Concurrency Semaphore & Async Logging | 5 | 5 | 2 | 2 | 14 |
| **Total** | **All System Capabilities** | **35** | **35** | **8** | **4** | **82** |

---

## 5. Test Runner Instructions

### Environment Setup
All tests execute under the root virtual environment:
- Python: `3.12+` / `3.14`
- Virtualenv: `.\.venv\Scripts\pytest.exe`
- Working Directory: `c:\Users\peddi\Desktop\Bots\Betadesk`

### Execution Commands

1. **Run the 4-Tier Opaque-Box E2E Test Suite**:
   ```powershell
   .\.venv\Scripts\pytest.exe backend/tests/test_e2e_opaque_suite.py -v
   ```

2. **Run by Specific Tier**:
   ```powershell
   # Run Tier 1 Feature Coverage
   .\.venv\Scripts\pytest.exe backend/tests/test_e2e_opaque_suite.py -k "TestTier1" -v

   # Run Tier 2 Boundary & Corner Cases
   .\.venv\Scripts\pytest.exe backend/tests/test_e2e_opaque_suite.py -k "TestTier2" -v

   # Run Tier 3 Cross-Feature Combinations
   .\.venv\Scripts\pytest.exe backend/tests/test_e2e_opaque_suite.py -k "TestTier3" -v

   # Run Tier 4 Real-World E2E Scenarios
   .\.venv\Scripts\pytest.exe backend/tests/test_e2e_opaque_suite.py -k "TestTier4" -v
   ```

3. **Run Existing Baseline Suite (Zero Regressions Verification)**:
   ```powershell
   .\.venv\Scripts\pytest.exe backend/tests/ -k "not test_e2e_opaque_suite" -q
   ```

4. **Run Full Unified Platform Test Suite**:
   ```powershell
   .\.venv\Scripts\pytest.exe backend/tests/ -q
   ```
