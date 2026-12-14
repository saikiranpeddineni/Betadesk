# Gates: Regression Audit & Root-Cause Loss Fixes (/unlazy)

OWNS: backend/**, frontend/**, GATES.md

Scope: Validate last week's modifications and fix the five root causes driving live trading losses and execution failures:
(1) Fix 100% OCO placement failure in AlpacaBroker._place_protective_order (take_profit=TakeProfitRequest).
(2) Fix stop-widening without target rescaling in RiskManager.evaluate_entry (prevent 0.24:1-0.80:1 inverted R:R).
(3) Fix premature decay-exit/scratch & micro-tranche banking in engine.py / peak.py (respect incubation, stop 0.30R micro-banking).
(4) Restore hard ML low-probability block and disable negative-expectancy Gemini Advisory Cut by default.
(5) Fix regular_entry_minutes regression (default 0 so non-ORB strategies are not starved after 11:00 ET) and self_improve duplicate challenger spam.
(6) Verify full backend test suite, frontend build, and standard backtest/replay parity with zero regressions.

- [x] G1: AlpacaBroker._place_protective_order uses TakeProfitRequest for OrderClass.OCO and passes real alpaca-py Pydantic validation.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_oco_uses_take_profit_request" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=a9143abc6c035fb031a51b9ca9e9fe3f7a739c2a0e12ad37ad587b7ba94e7bee; exit=0; EXPECT=matched; output-sha256=9963629dfd5f6026d769c396d7b894a08276d4edf3ad25d4d3ef5c214562e909; output-bytes=674; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G2: RiskManager.evaluate_entry rescales target or rejects inverted R:R when stop widening occurs (no 0.24:1 entries).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_stop_widening_preserves_rr_or_rejects" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=c932ebd7e3c0707f7dfdacdcb4649cb6440b23d7a49cf692ddc09fbac0cbe95b; exit=0; EXPECT=matched; output-sha256=d6f8ccb9a6ff64a5e7fae9ea12793cd14c710cd09fd0114112a292245743c9d7; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G3: Decay exit/scratch respects bot_incubation_minutes and does not micro-bank winners at +0.30R.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_decay_respects_incubation_and_no_micro_bank" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=b12dbcd0ccf63b356610ee1553c5f8fb9c8b3e4a2acb12f181d02629569641e0; exit=0; EXPECT=matched; output-sha256=a110d4db58a6035e690267ca3be6e200b3bb3f0f68a152e94f79e9750b0a06aa; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G4: RiskManager blocks toxic low-probability ML signals (< 0.40) and Gemini Advisory Cut is disabled by default.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_ml_low_prob_blocked_and_gemini_cut_gated" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=7693951208e7520ae8a01b59bb165503bedc6325831812cac759fc626bb8f530; exit=0; EXPECT=matched; output-sha256=300e105e041a5f08e666341d221b4adf6806c42a56aa76c5d33f0c403ba9e75d; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G5: regular_entry_minutes defaults to 0 (no 11:00 ET ORB-only starvation) and self_improve does not spam duplicate challengers.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_no_orb_only_starvation_and_no_duplicate_challenger" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=7f69e2f8847baa29dac6c2a1e2ad10e7d01080df6b54782dfee87866ed0c4fc5; exit=0; EXPECT=matched; output-sha256=eaa030b56fdeb77af646ab0f96eb7898751aff237a8b60e0ec742022fee30a67; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G6: Uncommitted last-week/Dec-14 runner and execution-safety tests continue to pass without regression.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_bounded_runner.py backend/tests/test_strict_account_limits.py backend/tests/test_sweep_b_execution_safety.py backend/tests/test_live_dec11_fixes.py -q
  EXPECT: passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=e645ad194f5069fd4562ca5c87beb37535ac1275402ac6398fa37c106f0d38c3; exit=0; EXPECT=matched; output-sha256=8d089a74228fa09596cbb67e908955370739f18dcf03103f3b00930f84007ea5; output-bytes=670; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G7: Full backend test suite (excluding bash-only script test on Windows) passes with zero failures.
  CHECK: .venv\Scripts\pytest.exe backend/tests -k "not test_sh_env_parser_quoted_hash_and_opt_out" -q
  EXPECT: passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=a1aab7f3c7713f24b259983895998ff2f0578092e9c24c2d6997483dc1c1ce22; exit=0; EXPECT=matched; output-sha256=9feba25c28a72dd42dd04069673d7d25f2c5476c86da660abcd0867b0532a2a3; output-bytes=3925; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G8: Frontend TypeScript and Vite production build succeeds with zero errors.
  CHECK: npm run build --prefix frontend
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=f8811b9e5ae078f0be2ec402b1c3f6fbb9a5f68d8f35aab823651aed39724325; exit=0; EXPECT=matched; output-sha256=4cad1bbd8cf886af6f770b0d39755737be223725162b417cabe55925f7f06686; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries
