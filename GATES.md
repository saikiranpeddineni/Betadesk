# Gates: Restore Standard Benchmark Performance & Fix Macro Parity

OWNS: scratch/**, GATES.md, backend/app/backtest/engine.py, backend/app/ai/regime.py, backend/app/strategies/orb.py, backend/app/presets/active_settings.json

Scope: Fix backtest SPY parity, refine regime-aware strategy routing to prevent accidental ORB throttling, calibrate ORB cutoff to 14:30 ET, and re-run standard 3 backtests.

- [x] G1: Backtest engine automatically loads SPY for macro parity regardless of user symbol list.
  CHECK: .venv\Scripts\python.exe scratch/verify_g1_spy_load.py
  EXPECT: G1 VERIFICATION PASSED: SPY automatically loaded into replay data for macro parity

- [x] G2: Dynamic Market Regime Engine refined so ORB is not blanket-quarantined in bear trends or when SPY is offline.
  CHECK: .venv\Scripts\python.exe scratch/verify_g2_regime_routing.py
  EXPECT: G2 VERIFICATION PASSED: Dynamic regime router allows ORB breakdowns in bear trends and handles offline SPY

- [x] G3: ORB cutoff calibrated to 14:30 ET and idiosyncratic breakdown exemption implemented.
  CHECK: .venv\Scripts\python.exe scratch/verify_g3_orb_calibration.py
  EXPECT: G3 VERIFICATION PASSED: ORB entry cutoff calibrated to 14:30 ET with breakdown exemption

- [x] G4: Full unit and regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: passed

- [x] G5: Standard 3 Backtest Suites (Run 4, Run 3, Run 1) executed and verified.
  CHECK: .venv\Scripts\python.exe scripts/run_standard_3_backtests.py
  EXPECT: STANDARD 3 BACKTESTS COMPLETE (90-day excluded)
