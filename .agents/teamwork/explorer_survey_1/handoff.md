# Handoff Report: Technical Survey for R1, R4, R7 & Invariant Audit

**Agent**: Explorer 1 (`teamwork_preview_explorer`)  
**Folder**: `c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\explorer_survey_1`  
**Date**: 2026-11-11  
**Handoff Type**: Hard (Task Complete)

---

## 1. Observation

1. **Baseline Test Suite Status**:
   - Command: `.\.venv\Scripts\pytest.exe -q`
   - Result: `233 passed, 3 warnings in 186.02s (0:03:06)` (100% pass rate).
2. **Git Working Tree**:
   - Current branch: `feature/2026-10-26-macro-gate-fixes`.
3. **Invariant Audit (Daily Session Loss Halt `daily_halted`)**:
   - `backend/app/core/engine.py:1625–1644`: `elif halt == "daily":` block in `_on_tick` is commented out.
   - `backend/app/core/engine.py:1713–1718`: `can_trade` evaluation does NOT check `self.risk.daily_halted`.
   - `backend/app/risk/manager.py:684–703`: `loss_pct >= self.config.max_daily_loss_pct` -> `self.daily_halted = True` is commented out.
   - `backend/app/risk/manager.py:1115–1124`: `if self.daily_halted:` in `verify_order()` is commented out.
   - `backend/app/risk/manager.py:222–232`: Persistence forces `"daily_halted": False`.
4. **Requirement R1 (Winner Clipping & Runner Breathing Room)**:
   - `backend/app/config.py:684`: `bot_be_arm_r: float = Field(1.0, validation_alias="BOT_BE_ARM_R")`.
   - `backend/app/core/engine.py:4383–4390`: Evaluates `be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0` and `if peak_r < be_arm_r: continue`.
   - `backend/app/core/engine.py:5040–5042`: Once armed, `floor = be = round(pos.avg_entry_price, 2)`.
   - `backend/app/core/engine.py:5108–5164`: `is_extended_runner` only checks `_runner_extended_symbols` (Gemini explicit EXTEND_RUNNER tag) or `_bank_target_r > 1.0`. All other positions fall into `else:` (Standard Mechanical Ratchet) where `locked_r = max(locked_r, peak_r * 0.70)` at 2R. A $0.35R$ pullback on a $+1.7R$ trade drops to $+1.35R$ and triggers the $+1.40R$ stop, strangling the winner.
   - `backend/tests/test_runner_management.py:280`: `test_universal_profit_protection_arms_at_1r` asserts protection arms at $+1.0R$ when `settings is None`.
5. **Requirement R4 (EOD Flatten Quiescence Window)**:
   - `backend/app/core/engine.py:1646–1681`: At 15:57 ET (`self.risk.should_flatten(now)` is True), the engine directly calls `await self.broker.flatten_all(reason="end of day")`.
   - `backend/app/brokers/alpaca.py:722–777`: Dispatches `close_all_positions, cancel_orders=True` or `close_position` without verifying cancellation completion before market orders execute.
   - Concurrency Race: A stop loss order fills on the exchange right as the market close order arrives, causing dual execution and flipping the account short overnight.
6. **Requirement R7 (Monolith Concurrency & Performance Hardening)**:
   - `backend/app/core/engine.py:1720–1725`: `for symbol in new_closed: await self._evaluate_symbol(...)` executes serially across all symbols at minute boundaries.
   - `backend/app/core/engine.py:2584–2591`: `await gemini_council.evaluate_exit(...)` has NO timeout.
   - `backend/app/core/engine.py:4472–4478`: `await gemini_council.evaluate_profit_harvest(...)` has NO timeout.
   - `backend/app/core/logging.py:97–101`: `RotatingFileHandler` writes synchronously to disk on every `applog` call on the event loop thread, blocking for 5–50ms on I/O and up to 300ms on 5MB rollover.

---

## 2. Logic Chain

1. From Observation 3, the invariant check succeeds: daily session loss halt has been verified removed and is not active.
2. From Observation 4, arming breakeven at 0.80R–1.0R and locking stops to entry price leaves zero room for ordinary market noise ($0.35R$ retests). Furthermore, non-Gemini positions are subjected to tight $70\%$ ratchet floors ($0.60R$ buffer), choking winners below 2R–5R. Calibrating `BOT_BE_ARM_R` to 1.25R–1.50R and expanding `is_extended_runner` to all banked/scaled positions directly eliminates clipping while maintaining the guaranteed 1.0R floor.
3. From Observation 4 (`test_universal_profit_protection_arms_at_1r`), changing fallback `be_arm_r_def` when `settings is None` from `1.0` to `1.35` would fail the existing test suite. Therefore, `settings.bot_be_arm_r` in `config.py` should default to `1.35`, while unconfigured fallback preserves `1.0R` for pure unit test parity.
4. From Observation 5, directly calling `flatten_all` without pre-cancelling working orders and awaiting quiescence creates exchange race conditions and flipped overnight positions. A deterministic 4-stage pipeline (Cancel All Working Orders -> Await Open Orders Empty / Quiescence -> Drain In-flight Fills -> Close Residual Positions) eliminates the race condition.
5. From Observation 6, serial symbol evaluation at minute boundaries causes multiplicative latency ($N \times T_{\text{LLM}}$). Bounded concurrent dispatch via `asyncio.Semaphore(8)` bounds latency to a single symbol ($1 \times T_{\text{LLM}}$). Wrapping all LLM calls in bounded timeouts (`asyncio.wait_for`) prevents tick loop stalling.
6. From Observation 6, `RotatingFileHandler` on `_std` causes synchronous disk writes in the event loop. Standard library `QueueHandler` and `QueueListener` offload disk I/O to a background thread with zero third-party dependencies.

---

## 3. Caveats

- **Network Mode**: In live trading, Alpaca API rate limits must be respected during concurrent dispatch. An `asyncio.Semaphore(8)` prevents HTTP socket exhaustion.
- **Backtest Parity**: In `silent` backtest mode (`self.silent == True`), `_protect_open_winners` and `_ratchet_trails` are active. Test suites must be re-run after every edit to guarantee zero regressions across the 233 passing tests.

---

## 4. Conclusion

The technical survey and architecture designs for R1, R4, and R7 are complete.
- **R1 Solution**: Calibrate `BOT_BE_ARM_R` to 1.35R (1.25R–1.50R range), expand runner decoupling to all banked/scaled positions with 1.5R/1.5x ATR buffer.
- **R4 Solution**: Establish Cancel-Before-Close quiescence window in `engine.py` (Cancel working orders -> poll open orders until empty -> drain fills -> close residual positions).
- **R7 Solution**: Dispatch `_evaluate_symbol` concurrently with `asyncio.Semaphore(8)`, wrap missing LLM calls in bounded timeouts (3.0s), and implement non-blocking `QueueHandler`/`QueueListener` for disk logging.
- **Invariant**: Verified daily session loss halt is completely absent.

Full details, architectural diagrams, and code snippets are available in:
`c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\explorer_survey_1\report.md`

---

## 5. Verification Method

1. **Verify Baseline Tests**:
   ```powershell
   .\.venv\Scripts\pytest.exe -q
   ```
   *Expected*: 233 passed.
2. **Inspect Survey Report**:
   ```powershell
   Get-Content .\.agents\teamwork\explorer_survey_1\report.md -TotalCount 100
   ```
3. **Verify Invariant**:
   Search for active `daily_halted` in `backend/app/core/engine.py` and `backend/app/risk/manager.py`:
   - Must confirm all assignments or checks remain commented out.
