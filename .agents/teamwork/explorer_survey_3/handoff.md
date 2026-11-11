# Handoff Report: Explorer Survey 3

## 1. Observation
1. **Baseline Git State**:
   - Command: `git status`
   - Active branch: `feature/2026-10-26-macro-gate-fixes`.
   - Untracked files: `.agents/teamwork/`.
   - Invariant: `daily_halted` is verified absent.
2. **Baseline Tests & Build**:
   - Command: `uv run pytest -q` in `backend/`
   - Result: `233 passed, 3 warnings in 82.08s (0:01:22)` (100% pass rate, 0 failures).
   - Command: `npm run build` in `frontend/`
   - Result: `✓ built in 4.30s`, 0 TypeScript/Vite errors.
3. **R3 Portfolio Tracker Strategy Attribution**:
   - In `backend/app/portfolio/tracker.py` line 143:
     `self._lots[symbol] = _OpenLot(qty=signed, avg_price=fill.price, entry_ts=fill.ts, strategy=fill.strategy)`
   - In `backend/app/brokers/base.py` line 25:
     `Fill` definition lacks a `client_order_id` field.
   - In `backend/app/brokers/alpaca.py` line 335:
     `parts = cid_str.split("_"); if len(parts) >= 3: strategy = parts[1]`
     This truncates multi-word strategies like `bear_momentum` and `gap_and_go` into `"bear"` and `"gap"`.
   - In `backend/app/brokers/alpaca.py` line 674:
     `_fill_meta` does not inspect `o.client_order_id`, defaulting unmapped fills to `strat, last_reason = self._symbol_meta.get(symbol, ("alpaca", ""))`.
4. **R3 Partial Fill Desynchronization**:
   - In `backend/app/core/engine.py` lines 3594–3601:
     `order.status = OrderStatus.FILLED; order.filled_qty = fill.qty` overwrites order quantity on partial fills instead of accumulating.
   - In `backend/app/brokers/alpaca.py` line 965:
     Exception fallback in `update_stop_loss` reverts to `qty = int(float(stop_orders[0].qty))` (the original full order size), which risks submitting oversized stops on partial fills.
   - In `backend/app/core/engine.py` line 3659:
     `max_allowed_dist = cfg_max_risk / fill.qty` sizes stop distance based on single partial fill quantity rather than total position.
5. **R6 Warmup Signal Confirmation**:
   - In `backend/app/ai/features.py` lines 70–71:
     `latest_feature_row` returns `None` during the initial 30 bars due to indicator NaNs.
   - In `backend/app/ai/model.py` lines 135–136:
     `if features is None or features[FEATURE_COLUMNS].isna().any(): return 0.5`
   - In `backend/app/strategies/pipeline.py` lines 135–147:
     `ml = 0.5` is compared against `ml_threshold = 0.48`. Since `0.5 >= 0.48`, warmup signals pass the ML gate without deterministic confirmation.
6. **R6 ML Probability Calibration**:
   - In `backend/app/ai/model.py` lines 85–94:
     `predict_proba` returns raw tree probabilities from `HistGradientBoostingClassifier` without Platt scaling or bounded logistic calibration under high volatility.

## 2. Logic Chain
1. Step 1 (From Observation 1 & 2): The baseline repository is healthy with 233 passing tests and a 4.30s clean frontend build, operating strictly on `feature/2026-10-26-macro-gate-fixes`.
2. Step 2 (From Observation 3): When bracket orders fill asynchronously or server-side on Alpaca, `_meta` lacks order IDs, and `_fill_meta` does not inspect `client_order_id`. Because `Fill` drops `client_order_id`, `tracker.py` receives generic `"alpaca"` or `"manual"` strategies and sets `lot.strategy` accordingly. Multi-word strategy names are also corrupted by `split("_")`. Consequently, `TradeRecord.strategy` written to `alphadesk.db` loses accurate attribution.
3. Step 3 (From Observation 4): During partial fills, overwriting `order.filled_qty = fill.qty` and marking `FILLED` causes engine desynchronization. If `get_open_position` fails in `alpaca.update_stop_loss`, falling back to `stop_orders[0].qty` replaces the stop order with the larger pre-fill quantity, creating inverted position risk.
4. Step 4 (From Observation 5): Because `latest_feature_row` returns `None` for the first 30 bars, `score_action` returns 0.5. Since the pipeline threshold is 0.48, every warmup signal passes unconditionally, exposing the portfolio to unconfirmed opening auction volatility traps.
5. Step 5 (From Observation 6): Tree-based probabilities exhibit high variance and extreme overconfidence in volatile markets. Without Platt scaling or bounded logistic calibration, high-volatility spikes generate false-positive ML approvals.

## 3. Caveats
- No changes have been committed or applied to the source files (investigation was strictly read-only).
- While `HistGradientBoostingClassifier` is the primary GBDT in `model.py`, if `lightgbm` is installed in specific deployments, the calibration wrapper applies identically.
- Replaying historical SQLite DB files in `data/` was out of scope for this investigation phase.

## 4. Conclusion
- **R3 Fix Path**:
  1. Add `client_order_id: str = ""` to `Fill` in `app/brokers/base.py`.
  2. Implement robust multi-word strategy decoding in `app/portfolio/tracker.py` and pass `client_order_id` in `alpaca.py` and `paper.py`.
  3. In `engine.py`, accumulate `order.filled_qty` and use `OrderStatus.PARTIALLY_FILLED` until fully filled.
  4. Ensure stop replacement strictly enforces `live_qty` from `pos.qty` without falling back to stale original order quantities.
- **R6 Fix Path**:
  1. In `app/strategies/pipeline.py`, detect warmup state (`features is None or len(df) < 30`) and enforce deterministic price & VWAP confirmation (requiring `close >= vwap` and `close >= open` for longs, `close <= vwap` and `close <= open` for shorts).
  2. In `app/ai/model.py`, apply bounded logistic calibration damping probability extremes toward 0.50 under high-volatility regimes (`atr_pct > 2.5` or `vol_z > 2.0`).

## 5. Verification Method
1. **Test Suite Verification**:
   ```powershell
   uv run pytest -q backend/
   ```
   Must pass with 233+ tests and 0 failures.
2. **Frontend Build Verification**:
   ```powershell
   npm run build --prefix frontend
   ```
   Must build cleanly with 0 TypeScript errors.
3. **Targeted Unit Tests to Implement**:
   - `test_tracker_strategy_provenance_multiword_prefix`: verifies `s_bear_momentum_...` decodes to `bear_momentum` in `TradeRecord`.
   - `test_pipeline_warmup_requires_vwap_confirmation`: verifies signals with `close < vwap` during warmup are rejected.
   - `test_model_high_volatility_bounded_calibration`: verifies probability damping under high ATR.
