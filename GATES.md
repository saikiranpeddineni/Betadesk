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
  EVIDENCE: automatic-evidence=v1; definition-sha256=a9143abc6c035fb031a51b9ca9e9fe3f7a739c2a0e12ad37ad587b7ba94e7bee; exit=0; EXPECT=matched; output-sha256=1f31de5482037e61cec6b0d305e8ce3422d51a328fed9680c4c2322004404f11; output-bytes=674; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G2: RiskManager.evaluate_entry rescales target or rejects inverted R:R when stop widening occurs (no 0.24:1 entries).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_stop_widening_preserves_rr_or_rejects" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=c932ebd7e3c0707f7dfdacdcb4649cb6440b23d7a49cf692ddc09fbac0cbe95b; exit=0; EXPECT=matched; output-sha256=30fd28919da0f9e2a3fd5a729dbcf736f22a30d2ad096df15fe9bddc7b4b3e94; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G3: Decay exit/scratch respects bot_incubation_minutes and does not micro-bank winners at +0.30R.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_decay_respects_incubation_and_no_micro_bank" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=b12dbcd0ccf63b356610ee1553c5f8fb9c8b3e4a2acb12f181d02629569641e0; exit=0; EXPECT=matched; output-sha256=9841ee9da1eeeaad57ba7a70b2143264f92eb4c31443de25cdddc4d3a232c902; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G4: RiskManager blocks toxic low-probability ML signals (< 0.40) and Gemini Advisory Cut is disabled by default.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_ml_low_prob_blocked_and_gemini_cut_gated" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=7693951208e7520ae8a01b59bb165503bedc6325831812cac759fc626bb8f530; exit=0; EXPECT=matched; output-sha256=27698655984b42274636d368abaaf0325d13480c262ddb37e38f3f3326e31780; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G5: regular_entry_minutes defaults to 0 (no 11:00 ET ORB-only starvation) and self_improve does not spam duplicate challengers.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_regression_and_loss_fixes.py -k "test_no_orb_only_starvation_and_no_duplicate_challenger" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=7f69e2f8847baa29dac6c2a1e2ad10e7d01080df6b54782dfee87866ed0c4fc5; exit=0; EXPECT=matched; output-sha256=045abbcb1672823eb1f2909ebaa205922ce52174afd84adc19b8cce1e34159a5; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G6: Uncommitted last-week/Dec-14 runner and execution-safety tests continue to pass without regression.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_bounded_runner.py backend/tests/test_strict_account_limits.py backend/tests/test_sweep_b_execution_safety.py backend/tests/test_live_dec11_fixes.py -q
  EXPECT: passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=e645ad194f5069fd4562ca5c87beb37535ac1275402ac6398fa37c106f0d38c3; exit=0; EXPECT=matched; output-sha256=44e9d3c4772b9329177ebd8342e2a48474a518ce6667c5dc80c73a7259ab0d29; output-bytes=670; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [ ] G7: Full backend test suite (excluding bash-only script test on Windows) passes with zero failures.
  CHECK: .venv\Scripts\pytest.exe backend/tests -k "not test_sh_env_parser_quoted_hash_and_opt_out" -q
  EXPECT: passed
  EVIDENCE: pending

- [x] G8: Frontend TypeScript and Vite production build succeeds with zero errors.
  CHECK: npm run build --prefix frontend
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=f8811b9e5ae078f0be2ec402b1c3f6fbb9a5f68d8f35aab823651aed39724325; exit=0; EXPECT=matched; output-sha256=1c61d97006ac13c6b7f64fcc46ee55b5a7021dd7a2aef13841181fe1bbe0500d; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries
