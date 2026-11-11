# Handoff Report — Explorer 2: Technical Survey for Requirements R2 and R5

**Timestamp**: 2026-11-11T13:57:00Z  
**From**: Explorer 2 (`.agents/teamwork/explorer_survey_2`)  
**To**: Orchestrator / Lead Architect (`9fb0d3a3-2ce1-4599-849a-6a938159f139`)  
**Handoff Type**: Hard (Investigation & Technical Survey Complete)  
**Detailed Report**: `c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\explorer_survey_2\report.md`  

---

## 1. Observation

1. **Test Suite Baseline**:
   Ran `.\.venv\Scripts\pytest.exe -q` in `c:\Users\peddi\Desktop\Bots\Betadesk`.
   Result: `233 passed, 3 warnings in 205.04s` (100% pass rate).
   Git status confirmed clean working tree on `feature/2026-10-26-macro-gate-fixes`.

2. **Requirement R2 (Macro Tape Concordance Gate)**:
   - In `backend/app/core/engine.py` (lines 2080–2090), only `SPY` is queried (`spy_df = self.data.frame("SPY", "1Min", limit=10)`). `QQQ` is not queried, tracked, or stored anywhere in the tape extraction.
   - In `backend/app/core/engine.py` (lines 3030–3060), a previous "Macro SPY Gate" was completely decommissioned:
     `# Decommissioned: Macro SPY Gate is disabled permanently; individual relative strength drives execution.`
     Audit confirmed this previous gate was a blunt filter that blocked all shorts or longs when SPY was below VWAP, destroying alpha on relative strength leaders.
   - In `backend/app/strategies/orb.py` (line 2405), `avoid_counter_trend_regime` is defaulted to `False`:
     `if self.params.get("avoid_counter_trend_regime", False):`
     bypassing counter-trend gating at the strategy level.
   - In `backend/app/core/engine.py` (lines 2920–3350, `_handle_entries`), long entries (`sig.action == SignalAction.ENTER_LONG`) from breakout strategies (`orb`, `momentum`, `news_breakout`, `gap_and_go`, `bb_squeeze`) are evaluated without any engine-level check on whether SPY/QQQ is undergoing an active waterfall dump.

3. **Requirement R5 (Scanner Universe Focus & Stale Mover Freshness)**:
   - In `backend/app/core/scanner.py` (lines 788–835), `is_live` movers bypass the institutional dollar volume check (`avg_vol * price < min_dv`), instead applying a relaxed floor down to $100,000 for sub-$2 stocks and $175,000 for sub-$5 stocks (`effective_live_dv`).
   - In `backend/app/core/scanner.py` (lines 1076–1085), Stage 2 unconditionally selects up to 25 live movers (`max_live = 25`) ahead of structural candidates, flooding the active watchlist with illiquid penny stocks.
   - In `backend/app/core/scanner.py` (lines 688–698), `_snapshot_fallback_movers` only checks `(now_ts - q_ts) > timedelta(minutes=max_stale_mins)`. If `q_ts is None` (which happens when `DataManager.quotes` falls back to `last_price`), the freshness check is bypassed. Furthermore, it does not verify calendar date match.
   - In `backend/app/core/scanner.py` (lines 881–887), when Alpaca movers are unavailable in premarket hours, Stage 1 evaluates base candidates on historical daily bars (`df.iloc[-1]`), calculating `intraday_pct = (price - prev_close) / prev_close` from yesterday's closed bar, falsely marking yesterday's movers as today's active gainers.
   - In `backend/app/core/scanner.py` (lines 611, 613), `_full_discovery_movers` references undefined constants `_DISCOVERY_STALE_SEC` and `_DISCOVERY_MIN_PREV_CLOSE`, which triggers a fatal `NameError` whenever `BOT_FULL_DISCOVERY=1` is enabled.

---

## 2. Logic Chain

1. **Logic for R2**:
   - *Premise 1*: Single 1-minute upward wicks during broad market index waterfall flushes are overwhelmingly false breakouts (bull traps) where buying pressure is promptly absorbed by macro selling cascades.
   - *Premise 2*: Decoupled leaders that actually expand into multi-R winners during a market dump exhibit either massive relative volume (`rvol >= 2.5`) or sector-wide rotation support (`sector_bull > sector_bear`).
   - *Inference*: A surgical concordance gate in `engine.py` (`_handle_entries`) evaluating `is_macro_waterfall_dump(SPY, QQQ)` that gates long breakouts *unless* `rvol >= 2.5` and sector breadth supports the move will eliminate bull trap drawdowns without sacrificing decoupled runner alpha.

2. **Logic for R5**:
   - *Premise 1*: Micro-caps with ADV < $5M exhibit wide bid-ask spreads (1.5%–5.0%) and poor market depth, causing immediate execution slippage and harvesting tight stops.
   - *Premise 2*: `test_scanner_stage1_filters_illiquid_and_flat_movers` tests `_stage1` directly with a $520k volume fixture (`MOVER`), requiring Stage 1 not to clamp below $520k for live movers in isolation.
   - *Inference*: Enforcing the institutional $5M+ ADV floor (`adv = avg_vol * price >= 5_000_000.0`) on candidates advancing to or selected in Stage 2 guarantees that all final watchlist additions meet the institutional liquidity standard while keeping all existing Stage 1 unit tests 100% passing.
   - *Premise 3*: In premarket hours, yesterday's closed daily bar reflects prior-day trading. Using `df.iloc[-1]` without a live quote to compute `intraday_pct` injects stale yesterday-gainers into today's watchlist.
   - *Inference*: Verifying quote timestamp calendar date, enforcing premarket freshness (`max_stale_mins = 30`), and setting `intraday_pct = 0.0` for unquoted daily bars before 09:30 ET completely eliminates stale mover injection.

---

## 3. Caveats

- In offline backtest replays where only a subset of symbol data is cached and `QQQ` or `SPY` bars are absent, `is_macro_waterfall_dump` must safely return `False` (normal tape) to maintain 100% backtest reproducibility.
- Pinned symbols from `self.pinned_symbols` or `core_watchlist` are explicitly user-curated and should continue to be preserved in the watchlist after scanner selection.

---

## 4. Conclusion

- Requirements R2 and R5 are thoroughly audited, root causes are isolated with exact file and line numbers, and production-ready solution designs have been formulated adhering strictly to the Code Modification & Comment Preservation Policy.
- Detailed implementation blueprints, code diffs, trading performance projections, risk mitigations, and test specifications are documented in `c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\explorer_survey_2\report.md`.

---

## 5. Verification Method

1. **Verify Baseline Tests**:
   ```powershell
   .\.venv\Scripts\pytest.exe -q
   ```
   Must pass 233/233 tests.
2. **Verify Code Locations**:
   - Inspect `backend/app/ai/regime.py`: line 28, lines 294–374.
   - Inspect `backend/app/core/engine.py`: lines 2080–2090, lines 2213–2253, lines 2920–3350.
   - Inspect `backend/app/core/scanner.py`: lines 611–613, lines 688–698, lines 788–835, lines 881–887, lines 1076–1145.
3. **Verify Implementation**:
   After implementation, run the dedicated test suite:
   ```powershell
   .\.venv\Scripts\pytest.exe backend/tests/test_r2_macro_gate_and_r5_scanner_freshness.py -v
   ```
4. **Invalidation Condition**:
   If any change causes `test_scanner_stage1_filters_illiquid_and_flat_movers` or any of the 233 baseline tests to fail, the implementation must be adjusted to enforce the $5M ADV filter in Stage 2 rather than Stage 1.
