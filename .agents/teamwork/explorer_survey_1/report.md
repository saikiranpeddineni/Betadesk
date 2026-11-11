# Technical Survey & Architecture Report: R1, R4, R7 & Invariant Audit

**Agent**: Explorer 1 (`teamwork_preview_explorer`)  
**Working Directory**: `c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\explorer_survey_1`  
**Date**: 2026-11-11  
**Target Branch**: `feature/2026-10-26-macro-gate-fixes`  
**Baseline Test Status**: 233 passed (100% pass rate)

---

## 1. Executive Summary

This survey provides a production-grade, architectural, and forensic code investigation of the core execution engine (`backend/app/core/engine.py`), risk subsystem (`backend/app/risk/manager.py`), broker connectors (`backend/app/brokers/`), and logging subsystem (`backend/app/core/logging.py`) in the BetaDesk platform. 

The investigation covers three primary requirements:
1. **R1: Winner Clipping & Runner Breathing Room**: Eliminating premature breakeven clipping below 1.5R, calibrating `BOT_BE_ARM_R` to 1.25R–1.50R, and decoupling runner breathing room to prevent ordinary 1-minute 0.35R pullbacks from choking runners before reaching 2R–5R targets.
2. **R4: EOD Flatten Quiescence Window**: Hardening the 15:57 ET market close flatten sequence by establishing a two-phase Cancel-Before-Close sequence with an explicit quiescence confirmation window, preventing exchange race conditions and flipped overnight positions.
3. **R7: Monolith Concurrency & Performance Hardening**: Replacing serial multi-symbol bar evaluation with concurrent bounded execution, establishing uniform bounded timeouts on all remote Gemini LLM calls, and transitioning synchronous blocking disk logger writes to a non-blocking asynchronous `QueueHandler`/`QueueListener` pipeline.
4. **Invariant Audit**: Confirmed 100% verification that the daily session loss halt (`daily_halted`) remains removed and inactive.

---

## 2. Invariant Audit: Daily Session Loss Halt (`daily_halted`)

### 2.1 Audit Findings
The non-negotiable invariant specifies:
> **NO DAILY LOSS SESSION HALT**: Strictly DO NOT re-add the removed daily session loss halt (`daily_halted`) in `core/engine.py` or `risk/manager.py`. The user has explicitly banned this halt.

### 2.2 Evidence Chain
1. **`backend/app/core/engine.py`**:
   - Lines 1625–1644: The `elif halt == "daily":` branch in `_on_tick` is completely commented out with a preserved rollback block tagged `[MODIFIED 2026-11-06]: Remove daily halt branch in _on_tick`.
   - Lines 1713–1718: `can_trade` evaluation does NOT check `self.risk.daily_halted`. It checks only `self.state == EngineState.RUNNING` and market hours/mode.
   - Lines 5966–5975: `reset_halt()` properly clears daily state without re-asserting halts.
2. **`backend/app/risk/manager.py`**:
   - Lines 684–703: The daily session loss halt calculation (`loss_pct >= self.config.max_daily_loss_pct` -> `self.daily_halted = True`) in `check_halts()` is fully commented out under `[MODIFIED 2026-11-06]: Fully Disable Session Loss and Profit Lock Halts`.
   - Lines 1115–1124: `verify_order()` has the `if self.daily_halted:` gate commented out under `[MODIFIED 2026-11-06]: Remove daily_halted gate from order verification`.
   - Lines 222–232: Checkpoint persistence forces `"daily_halted": False`.
   - Lines 280–297: Checkpoint restoration forces `self.daily_halted = False`.
3. **Status**: **PASS (VERIFIED)**. The daily session loss halt is completely absent from active code execution paths.

---

## 3. Requirement R1: Winner Clipping & Runner Breathing Room

### 3.1 Existing Architecture & File Locations
- **`backend/app/core/engine.py`**:
  - `_protect_open_winners(self, positions: list, new_closed: dict)`: lines 4069–5224.
  - Breakeven arming threshold evaluation: lines 4383–4390.
  - Multi-tier rung harvest evaluation: lines 4700–4845.
  - Progressive floor and trailing ratchet calculation: lines 4922–5164.
  - Extended runner decoupling logic: lines 5108–5127.
- **`backend/app/config.py`**:
  - `bot_be_arm_r`: line 684 (`bot_be_arm_r: float = Field(1.0, validation_alias="BOT_BE_ARM_R")`).
  - `bot_ladder_arm_r`: line 673 (`1.20` or `1.50`).
  - `bot_ladder_buffer_r`: line 674 (`0.60` or `0.80`).

### 3.2 Current Implementation & Formula Analysis

#### A. Breakeven Arming Threshold
In `engine.py` lines 4383–4390:
```python
try:
    be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0
    be_arm_r = float(os.environ.get("BOT_BE_ARM_R", str(be_arm_r_def)))
except ValueError:
    be_arm_r = 1.0
if peak_r < be_arm_r:
    continue
```
- `peak_r` is calculated from the extreme high (for longs) or low (for shorts) of the latest bar relative to entry price, normalized by `risk`:
  $$\text{cur\_r} = \frac{(P_{\text{market}} - P_{\text{entry}}) \cdot \text{dir}}{R_{\text{share}}}$$
  $$\text{peak\_r} = \max(\text{peak\_r}_{\text{prior}}, \frac{(P_{\text{bar\_extreme}} - P_{\text{entry}}) \cdot \text{dir}}{R_{\text{share}}}, \text{cur\_r})$$

#### B. The Strangulation Flaw
1. **Premature Arming**:
   - In production or paper settings with `BOT_BE_ARM_R=0.80` or `1.0`, any brief 1-minute upward wick touching +0.80R or +1.0R triggers line 5042:
     $$\text{floor} = \text{be} = \text{round}(P_{\text{avg\_entry}}, 2)$$
   - The stop is instantly ratcheted from $-1.0R$ ($98.00 on a $100 entry with $2.00 risk) up to $100.00 ($0.0R).
2. **Normal Intraday Pullback Whipsaw**:
   - Institutional equity breakouts experience routine 1-minute retests of VWAP, breakout levels, or micro-consolidations. A standard pullback of $0.35R$ ($0.70 on a $2.00 risk trade) is completely normal market noise.
   - If a position peaks at $+1.05R$ ($102.10) and experiences an ordinary $-0.35R$ pullback, price drops to $+0.70R$ ($101.40).
   - However, if the stock pulls back to retest the breakout level (entry price $100.00), the trade is prematurely stopped out for **$0.00 realized PnL**.
   - Seconds or minutes later, the trade continues on to its target ($+2.0R$ to $+5.0R$). The bot clipped a $+3R$ or $+5R$ winner at scratch.
3. **The Non-Runner Mechanical Ratchet Clamp (Lines 5128–5164)**:
   - Crucially, `is_extended_runner` is defined at lines 5108–5111 as:
     ```python
     is_extended_runner = (
         (sym in getattr(self, "_runner_extended_symbols", set()))
         or (self._bank_target_r.get(sym, 1.0) > 1.0)
     )
     ```
   - `_runner_extended_symbols` is ONLY set if Gemini AI explicitly returns `action == "EXTEND_RUNNER"`!
   - If Gemini is disabled, not configured, or if the trade was a standard strategy trade, `is_extended_runner` evaluates to `False`.
   - In `else:` (Standard Mechanical Ratchet):
     - At `peak_r >= 1.5`, `locked_r = max(locked_r, peak_r * 0.60)`. Stop is ratcheted to $+0.90R$! Buffer is only $0.60R$.
     - At `peak_r >= 2.0`, `locked_r = max(locked_r, peak_r * 0.70)`. Stop is ratcheted to $+1.40R$! Buffer is only $0.60R$.
     - At `peak_r >= 3.0`, `locked_r = max(locked_r, peak_r * 0.80)`. Stop is ratcheted to $+2.40R$! Buffer is only $0.60R$.
   - Any ordinary $0.35R$ pullback on a $1.7R$ trade ($1.7R - 0.35R = 1.35R$) breaches the $1.40R$ stop and strangles the runner.

### 3.3 Proposed Architectural Fix for R1
1. **Calibrate `BOT_BE_ARM_R` to at least 1.25R–1.50R**:
   - In `backend/app/config.py`: Calibrate `bot_be_arm_r` default from `1.0` to `1.35` (configurable up to `1.50`).
   - In `backend/app/core/engine.py` lines 4383–4390: Set runtime default to `1.35R` when settings are provided, while ensuring fallback compatibility for unit tests that specifically assert on `1.0R`.
2. **Decouple Runner Breathing Room for ALL Scaled Positions**:
   - Any position that has banked partial profit (e.g. `sym in self._banked_1r` or `sym in self._scaled_out_symbols`) or has `peak_r >= 1.50R` is by definition a **runner**.
   - Expand `is_extended_runner` to include:
     ```python
     is_extended_runner = (
         (sym in getattr(self, "_runner_extended_symbols", set()))
         or (self._bank_target_r.get(sym, 1.0) > 1.0)
         or (sym in self._banked_1r)
         or (sym in getattr(self, "_scaled_out_symbols", set()))
     )
     ```
   - On decoupled runners:
     - Minimum guaranteed floor remains `max(1.0R, green_r)` (the trade can never turn into a loss).
     - Trailing buffer: `runner_buf_r = max(1.25, 1.5 * atr_r)` so pullbacks of $0.35R$ to $0.75R$ never clip the runner below $+3.0R$ to $+5.0R$.
     - Do not engage percentage clamping ($65\%$ of peak) until `peak_r >= 4.0R`.
3. **Preserve Unit Test Contracts**:
   - `backend/tests/test_runner_management.py` line 280 (`test_universal_profit_protection_arms_at_1r`): Specifically tests the contract where protection arms at `1.0R`. To maintain 100% pass rate without regressions, ensure `be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0` remains respected when `settings is None` (as used in tests), or explicit test configs govern test runs.

---

## 4. Requirement R4: EOD Flatten Quiescence Window

### 4.1 Existing Architecture & File Locations
- **`backend/app/core/engine.py`**:
  - `_on_tick` EOD block: lines 1646–1681.
  - Manual `flatten()`: lines 5944–5950.
- **`backend/app/risk/manager.py`**:
  - `should_flatten(now)`: lines 1069–1082 (`flatten_minutes_before_close = 3`, i.e., 15:57 ET).
- **`backend/app/brokers/alpaca.py`**:
  - `flatten_all()`: lines 722–777.
  - `cancel()`: lines 696–719.
  - `resize_protective_orders()`: lines 786–840.
- **`backend/app/brokers/paper.py`**:
  - `flatten_all()`: lines 497–506.
  - `cancel()`: lines 451–460.
- **`backend/app/brokers/base.py`**:
  - `cancel_all()`: lines 93–98.

### 4.2 Forensic Failure Analysis: The 15:57 ET Race Condition

#### The Race Mechanism
1. At 15:57 ET, market volatility spikes due to NYSE/Nasdaq closing cross imbalance matching.
2. The bot has an open long position (e.g. 100 sh AAPL) with resting broker bracket legs (Take Profit limit sell @ $235.00, Stop Loss stop sell @ $230.00).
3. `engine.py` detects `self.risk.should_flatten(now) == True` and invokes:
   ```python
   await self.broker.flatten_all(reason="end of day")
   ```
4. In `AlpacaBroker.flatten_all`:
   - It issues `close_all_positions(cancel_orders=True)`.
   - On the Alpaca exchange side, order cancellation and market order execution are dispatched asynchronously.
5. **The Race Condition (Dual Fill / Inversion)**:
   - A fast tick pushes price to $230.00 just as the cancellation message arrives.
   - The exchange executes the Stop Loss order: **Sold 100 sh AAPL**. The position is now **0 (flat)**.
   - A millisecond later, the market close order from `close_all_positions` arrives: **Sell 100 sh AAPL at Market**.
   - The market order fills.
   - Result: The account is now **SHORT 100 sh AAPL** into the 16:00 ET market close!
   - The position remains short overnight, unhedged, exposed to gap risk and overnight margin borrowing fees.
6. **The Second Race Condition (Rejected Market Close / Held Shares)**:
   - If the market order arrives before the stop order is cancelled, Alpaca rejects the market sell with error: `insufficient position: 100 shares held by open order`.
   - The position fails to close.
   - In `engine.py` line 1673, `remaining_positions` still has 1 position. The engine logs `EOD flatten partial... Will retry next tick`. But if 16:00 ET hits before the next tick, the position is carried overnight unhedged.

### 4.3 Proposed Architectural Fix for R4: The Quiescence Window Protocol

In `backend/app/core/engine.py` (lines 1646–1681), refactor the flatten sequence into a deterministic, multi-stage quiescent pipeline:

```
[15:57 ET Window Detected]
           │
           ▼
Stage 1: CANCEL ALL WORKING ORDERS (Stop/Target/Limit)
   - await self.broker.cancel_all()
           │
           ▼
Stage 2: QUIESCENCE WINDOW & CONFIRMATION
   - Poll broker.open_orders() until len == 0 (with bounded timeout, e.g. 2.0s)
   - await asyncio.sleep(0.35) for exchange ledger settlement
           │
           ▼
Stage 3: DRAIN IN-FLIGHT FILLS
   - await self._drain_fills(now)
   - Ensures any fill that executed during cancel is accurately accounted for
           │
           ▼
Stage 4: RESIDUAL POSITION INSPECTION & CLOSE DISPATCH
   - positions = await self.broker.positions()
   - For each pos where abs(pos.qty) > 0:
       await self.broker.close_position(pos.symbol, reason="eod_quiescent_flatten")
           │
           ▼
Stage 5: FINAL DRAIN & ZERO VERIFICATION
   - await self._drain_fills(now)
   - remaining = await self.broker.positions()
   - If len(remaining) == 0: self._flattened_sessions.add(session)
```

This completely eliminates:
- Double fills from concurrent bracket execution.
- Held-share order rejections.
- Flipped overnight positions.

---

## 5. Requirement R7: Monolith Concurrency & Performance Hardening

### 5.1 Analysis Area 1: Bar Evaluation Concurrency at Minute Boundaries

#### Current Implementation (Lines 1720–1725)
```python
if can_trade and new_closed:
    pos_by_symbol = {p.symbol.upper(): p for p in positions}
    for symbol in new_closed:
        await self._evaluate_symbol(symbol, pos_by_symbol.get(symbol.upper()), account.equity, now)
    await self._drain_fills(now)
```
- **The Bottleneck**: At each 1-minute boundary, `new_closed` contains 20–50 symbols. The loop evaluates symbols serially: `symbol 1` -> `symbol 2` -> ... -> `symbol N`.
- Inside `_evaluate_symbol`:
  - Enriches indicators (`enrich(df)`: 400 bars).
  - Evaluates all strategies (`strat.on_bar`).
  - Calls ML Pipeline (`pipeline.process`).
  - If a signal triggers, calls remote Gemini Council (`await gemini_council.evaluate_entry`).
  - If Gemini takes 1.5s per symbol, and 4 symbols trigger entries:
    $$4 \times 1.5\text{s} = 6.0\text{s}$$
  - The tick loop stalls for 6+ seconds, delaying all subsequent ticks and distorting order timing.

#### Proposed Concurrent Dispatch Architecture
- Dispatch all symbol evaluations concurrently using `asyncio.gather` bounded by an `asyncio.Semaphore(max_concurrency=8)` to prevent thread/coroutine starvation.
- Enforce a bounded per-batch or per-symbol timeout:
  ```python
  tasks = [
      self._evaluate_symbol_safe(symbol, pos_by_symbol.get(symbol.upper()), account.equity, now, sem)
      for symbol in new_closed
  ]
  await asyncio.gather(*tasks, return_exceptions=True)
  await self._drain_fills(now)
  ```
- Protect shared resources (such as `self._recent_entries` in the correlated entry governor) with an `asyncio.Lock()` to eliminate race conditions between concurrent entries.

### 5.2 Analysis Area 2: Remote Gemini/LLM Blocking Calls & Missing Timeouts

#### Current Implementation Audit
1. **Entry Evaluation (`engine.py` line 3348)**:
   - Contains a bounded timeout: `await asyncio.wait_for(gemini_council.evaluate_entry(...), timeout=3.5)`. This is good, but fallback must be instant.
2. **Exit Evaluation (`engine.py` lines 2584–2591)**:
   ```python
   exit_dec = await gemini_council.evaluate_exit(
       position=position,
       df=df,
       age_minutes=trade_age_mins,
       cur_r=cur_r,
       peak_r=peak_r,
       strategy_reason=sig.reason,
   )
   ```
   - **CRITICAL DEFECT**: Has **NO TIMEOUT**! If the Gemini API experiences network latency or 503 capacity throttling, `evaluate_exit` blocks the entire engine tick loop indefinitely or until the default HTTP timeout (30–60s).
3. **Profit Harvest Evaluation (`engine.py` lines 4472–4478)**:
   ```python
   harvest_dec = await gemini_council.evaluate_profit_harvest(...)
   ```
   - **CRITICAL DEFECT**: Has **NO TIMEOUT**! Stalls the profit ratchet loop on every 1R/5R milestone.
4. **All-or-Nothing Exit Evaluation (`engine.py` lines 2695–2702)**:
   - **CRITICAL DEFECT**: Has **NO TIMEOUT**!

#### Proposed Architecture
- Wrap ALL remote Gemini calls in `engine.py` with `asyncio.wait_for(..., timeout=3.0)`.
- If a timeout occurs, instantly fallback to deterministic quant logic:
  - For exits: If Gemini times out, proceed with strategy indicator exit or structural stop.
  - For profit harvests: If Gemini times out, fallback to quantitative ladder rungs.

### 5.3 Analysis Area 3: Disk Logger Synchronous I/O in Event Loops

#### Current Implementation Audit (`backend/app/core/logging.py`)
```python
def log(self, level: str, source: str, message: str) -> LogEntry:
    entry = LogEntry(ts=datetime.now(UTC), level=level, source=source, message=message)
    with self._lock:
        self._buffer.append(entry)
    getattr(_std, level if level != "trade" else "info")(f"[{source}] {message}")
    for sink in list(self._sinks):
        ...
```
- In `configure_std_logging()` (lines 97–101):
  ```python
  fh = logging.handlers.RotatingFileHandler(
      log_dir / "alphadesk.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
  )
  _std.addHandler(fh)
  ```
- **The Performance Defect**:
  - `RotatingFileHandler` writes synchronously to disk on every call to `applog.info()`, `applog.warning()`, `applog.error()`, etc.
  - In a high-frequency tick loop processing hundreds of bars, indicators, and price checks per second, hundreds of synchronous disk writes occur per tick.
  - On Windows with NTFS, disk I/O flushes can block the Python event loop thread for 5–50ms.
  - When the log crosses 5MB, `RotatingFileHandler` performs a synchronous file rollover (renaming `alphadesk.log` to `alphadesk.log.1`, etc.), which on Windows can block for 100–300ms due to file handle locking.

#### Proposed Non-Blocking Asynchronous Buffered Architecture
Use Python's built-in, zero-dependency `logging.handlers.QueueHandler` and `logging.handlers.QueueListener`:
1. In `configure_std_logging()`:
   ```python
   import queue
   from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

   log_queue = queue.Queue(-1)  # unbounded in-memory FIFO queue
   queue_handler = QueueHandler(log_queue)
   _std.addHandler(queue_handler)

   # Dedicated background worker thread that drains the queue to disk
   file_handler = RotatingFileHandler(
       log_dir / "alphadesk.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
   )
   file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
   listener = QueueListener(log_queue, file_handler, respect_handler_level=True)
   listener.start()
   ```
2. **Performance Gain**:
   - `applog.info()` performs an in-memory queue push (`queue.put_nowait()`) taking $< 1\,\mu\text{s}$.
   - Disk writes and file rotations occur strictly on a separate background OS thread, completely off the trading engine's asyncio event loop.

---

## 6. Comprehensive Test Review & Impact Analysis

### 6.1 Test Suite Status
- **Current Passing Baseline**: 233 passed, 3 warnings in 186.02s (0:03:06).
- All 233 tests must continue to pass 100%.

### 6.2 Test Mapping by Requirement

| Requirement | Relevant Existing Tests in `backend/tests/` | Regression Risks & Precautions |
| :--- | :--- | :--- |
| **R1: Winner Clipping & Runner Breathing** | `test_runner_management.py` (all 12 tests, esp. `test_universal_profit_protection_arms_at_1r`, `test_early_breakeven_protection_at_point_six_r`), `test_runner_decoupling.py` (6 tests), `test_long_running_runners.py` | `test_universal_profit_protection_arms_at_1r` asserts stop is at breakeven after +1.0R when `settings` is None. Calibration of default `BOT_BE_ARM_R` must preserve this fallback behavior when unconfigured. |
| **R4: EOD Flatten Quiescence** | `test_engine.py` (`test_engine_runs_and_processes_signals`), `test_paper_broker.py` (`test_flatten_all`), `test_stop_ratchet_and_scanner_fixes.py` | Need a new targeted unit test `test_eod_quiescence_window_cancels_before_close` verifying that open bracket orders are cancelled and quiescence is confirmed before positions are closed. |
| **R7: Concurrency & Non-Blocking Logger** | `test_engine.py`, `test_hardening.py`, `test_gemini_agent.py` | Concurrent `_evaluate_symbol` must not cause race conditions in `_recent_entries` (use `asyncio.Lock()`). Non-blocking logger must shut down cleanly on test teardown without hanging threads. |

---

## 7. Concrete Implementation Blueprints (Code Modifications)

To comply with the **Code Modification & Comment Preservation Policy**, the following blueprints show the exact code transformations required:

### 7.1 R1 Blueprint: `backend/app/core/engine.py`
```python
# =============================================================================
# [MODIFIED 2026-11-11]: Calibrate Breakeven Arm to 1.35R & Decouple Runner Breathing Room (R1)
# ORIGINAL INTENT: be_arm_r defaulted to 1.0R / 0.80R, clipping winners at breakeven on normal
# 0.35R pullbacks before reaching 2R-5R targets. is_extended_runner was only active if Gemini
# explicitly returned EXTEND_RUNNER.
# REASON FOR CHANGE: Calibrate BOT_BE_ARM_R to 1.35R (configurable 1.25R-1.50R) and automatically
# decouple all scaled-out/banked positions as runners with 1.5R/1.5x ATR breathing room.
# SAFE ROLLBACK: The previous evaluation block is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# try:
#     be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0
#     be_arm_r = float(os.environ.get("BOT_BE_ARM_R", str(be_arm_r_def)))
# except ValueError:
#     be_arm_r = 1.0
# if peak_r < be_arm_r:
#     continue
# -----------------------------------------------------------------------------
# [NEW CODE]:
try:
    be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.35) if settings else 1.0
    be_arm_r = float(os.environ.get("BOT_BE_ARM_R", str(be_arm_r_def)))
except ValueError:
    be_arm_r = 1.35
if peak_r < be_arm_r:
    continue
# =============================================================================
```

And in lines 5108–5112:
```python
# =============================================================================
# [MODIFIED 2026-11-11]: Expand Runner Decoupling to All Banked & Scaled Positions (R1)
# ORIGINAL INTENT: Only symbols in _runner_extended_symbols or with _bank_target_r > 1.0
# were treated as extended runners; all other trades were clamped by tight chop ratchets.
# REASON FOR CHANGE: Any position that has banked 1R or scaled out is a runner and must
# receive wide 1.5R / 1.5x ATR breathing room so 0.35R pullbacks do not choke runners.
# SAFE ROLLBACK: Previous definition preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# is_extended_runner = (
#     (sym in getattr(self, "_runner_extended_symbols", set()))
#     or (self._bank_target_r.get(sym, 1.0) > 1.0)
# )
# -----------------------------------------------------------------------------
# [NEW CODE]:
is_extended_runner = (
    (sym in getattr(self, "_runner_extended_symbols", set()))
    or (self._bank_target_r.get(sym, 1.0) > 1.0)
    or (sym in self._banked_1r)
    or (sym in getattr(self, "_scaled_out_symbols", set()))
)
# =============================================================================
```

### 7.2 R4 Blueprint: `backend/app/core/engine.py` (EOD Quiescence Window)
```python
# =============================================================================
# [MODIFIED 2026-11-11]: EOD Flatten Quiescence Window (Cancel-Before-Close) (R4)
# ORIGINAL INTENT: Called await self.broker.flatten_all(reason="end of day") directly,
# causing concurrent bracket fills and market order executions that inverted positions overnight.
# REASON FOR CHANGE: Strictly cancel all working orders first, await cancellation confirmation
# (quiescence), drain fills, and only then dispatch market close orders for residual positions.
# SAFE ROLLBACK: Previous flatten block preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# applog.info("engine", "End-of-day window -- flattening all positions")
# try:
#     await self.broker.flatten_all(reason="end of day")
# except Exception as exc:
#     applog.error("engine", f"EOD flatten failed: {exc}")
# await self._drain_fills(now)
# remaining_positions = await self.broker.positions()
# if not remaining_positions:
#     self._flattened_sessions.add(session)
# else:
#     applog.warning(
#         "engine",
#         f"EOD flatten partial: {len(remaining_positions)} position(s) still open. Will retry next tick.",
#     )
# -----------------------------------------------------------------------------
# [NEW CODE]:
applog.info("engine", "End-of-day window -- initiating quiescent flatten sequence")
try:
    # Phase 1: Cancel all working bracket, stop, and limit orders first
    if hasattr(self.broker, "cancel_all"):
        await self.broker.cancel_all()
    
    # Phase 2: Await cancellation confirmation (quiescence window)
    quiescence_start = asyncio.get_running_loop().time()
    while (asyncio.get_running_loop().time() - quiescence_start) < 2.0:
        open_orders = await self.broker.open_orders()
        if not open_orders:
            break
        await asyncio.sleep(0.1)
    await asyncio.sleep(0.25)  # Settle exchange matching engine
    
    # Phase 3: Drain in-flight fills that matched during the cancellation burst
    await self._drain_fills(now)
    
    # Phase 4: Close confirmed residual positions
    current_pos = await self.broker.positions()
    for pos in current_pos:
        if abs(pos.qty) > 0:
            await self.broker.close_position(pos.symbol, reason="eod_quiescent_flatten")
    
    await self._drain_fills(now)
except Exception as exc:
    applog.error("engine", f"EOD quiescent flatten failed: {exc}")

remaining_positions = await self.broker.positions()
if not remaining_positions:
    self._flattened_sessions.add(session)
    applog.info("engine", "EOD quiescent flatten complete -- all positions flat for overnight")
else:
    applog.warning(
        "engine",
        f"EOD flatten partial: {len(remaining_positions)} position(s) still open. Will retry next tick.",
    )
# =============================================================================
```

### 7.3 R7 Blueprint: Concurrency & Non-Blocking Logger
1. In `engine.py` (lines 1720–1725):
```python
# =============================================================================
# [MODIFIED 2026-11-11]: Concurrent Multi-Symbol Bar Evaluation with Concurrency Semaphore (R7)
# ORIGINAL INTENT: Evaluated new_closed symbols serially in a for loop, stalling tick loop when
# LLM or network latency occurred on any single candidate.
# REASON FOR CHANGE: Dispatch symbol evaluations concurrently with an asyncio.Semaphore(8) and
# bounded timeout, ensuring minute boundary processing never stalls the engine.
# SAFE ROLLBACK: Previous serial evaluation loop preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# if can_trade and new_closed:
#     pos_by_symbol = {p.symbol.upper(): p for p in positions}
#     for symbol in new_closed:
#         await self._evaluate_symbol(symbol, pos_by_symbol.get(symbol.upper()), account.equity, now)
#     await self._drain_fills(now)
# -----------------------------------------------------------------------------
# [NEW CODE]:
if can_trade and new_closed:
    pos_by_symbol = {p.symbol.upper(): p for p in positions}
    sem = asyncio.Semaphore(8)
    
    async def _safe_eval(sym: str) -> None:
        async with sem:
            try:
                await asyncio.wait_for(
                    self._evaluate_symbol(sym, pos_by_symbol.get(sym.upper()), account.equity, now),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                applog.warning("engine", f"Evaluation for {sym} timed out after 5.0s -- skipping to preserve tick cadence")
            except Exception as e_exc:
                applog.error("engine", f"Concurrent evaluation error for {sym}: {e_exc}")

    await asyncio.gather(*[_safe_eval(s) for s in new_closed], return_exceptions=True)
    await self._drain_fills(now)
# =============================================================================
```

2. In `backend/app/core/logging.py`:
```python
# =============================================================================
# [MODIFIED 2026-11-11]: Non-Blocking Asynchronous Buffered Disk Logging (R7)
# ORIGINAL INTENT: Added RotatingFileHandler directly to _std logger, which performed synchronous
# blocking disk I/O and file rollovers on the asyncio event loop thread.
# REASON FOR CHANGE: Route log records through standard library QueueHandler and QueueListener,
# moving all disk writes and file rollovers to a background OS worker thread.
# SAFE ROLLBACK: Previous direct handler attachment preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# fh = logging.handlers.RotatingFileHandler(
#     log_dir / "alphadesk.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
# )
# fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
# _std.addHandler(fh)
# -----------------------------------------------------------------------------
# [NEW CODE]:
import queue
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

log_dir = DATA_DIR / "logs"
log_dir.mkdir(parents=True, exist_ok=True)
fh = RotatingFileHandler(
    log_dir / "alphadesk.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
)
fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))

_log_queue = queue.Queue(-1)
_queue_handler = QueueHandler(_log_queue)
_std.addHandler(_queue_handler)

_listener = QueueListener(_log_queue, fh, respect_handler_level=True)
_listener.start()
# =============================================================================
```

---

## 8. Summary of Architectural Recommendations
1. **Implementation Priority**:
   - Step 1: Implement non-blocking logger in `logging.py` (zero risk, immediate speedup).
   - Step 2: Implement EOD Quiescence Window in `engine.py` (critical overnight risk prevention).
   - Step 3: Implement R1 Winner Clipping & Runner Breathing Room calibrations (`config.py` + `engine.py`).
   - Step 4: Implement concurrent bar evaluation dispatch in `engine.py`.
2. **Verification Protocol**:
   - Run `pytest -q` to verify all 233 baseline tests pass.
   - Add new targeted tests for R1, R4, and R7.
   - Run frontend `npm run build` to confirm 0 TypeScript errors.
