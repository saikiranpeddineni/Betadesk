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

# Gates: Execution Log & Trade Anomaly Audit (/unlazy)

OWNS: scratch/audit_log_anomalies.py, scratch/audit_trade_payloads.py, GATES.md

Scope: Comprehensive audit of all backtest and live execution logs (task-1999, task-2202, task-2297, task-2335, alphadesk.db) to identify execution slippage, risk quarantine bugs, exit anomalies, and edge-case failures.

- [x] A1: Comprehensive error & traceback scanner over all task logs exits zero with structured anomaly inventory.
  CHECK: .venv\Scripts\python.exe scratch/audit_log_anomalies.py --category errors
  EXPECT: A1 LOG ERROR AUDIT COMPLETE

- [x] A2: Slippage & stop tightening anomaly audit over all logs exits zero with quantified slippage distribution.
  CHECK: .venv\Scripts\python.exe scratch/audit_log_anomalies.py --category slippage
  EXPECT: A2 SLIPPAGE AUDIT COMPLETE

- [x] A3: Ticker quarantine & cooldown logic audit exits zero with lockout frequency and false-positive checks.
  CHECK: .venv\Scripts\python.exe scratch/audit_log_anomalies.py --category risk_quarantine
  EXPECT: A3 RISK QUARANTINE AUDIT COMPLETE

- [x] A4: Trade payload consistency & exit reason anomaly audit across all backtests exits zero.
  CHECK: .venv\Scripts\python.exe scratch/audit_trade_payloads.py
  EXPECT: A4 TRADE PAYLOAD AUDIT COMPLETE

# Gates: Live Parity, Penny Stock Trading & Live Engine Audit (/unlazy)

OWNS: backend/app/core/engine.py, data/alphadesk.db, scratch/run_10_session_backtests.py, GATES.md

Scope: Implement penny stock spread-cushioned stop adjustments, sync live database risk parameters (disable 2% profit lock, max_open_positions=20, symbol_max_daily_losses=2), and audit today's live engine execution logs.

- [x] B1: Penny stock slippage stop protection implemented and verified with minimum risk buffer.
  CHECK: .venv\Scripts\python.exe scratch/verify_penny_stock_stop.py
  EXPECT: VERIFICATION SUCCESS: Penny stock stop protection confirmed!

- [x] B2: Live database risk parameters synchronized in data/alphadesk.db (enable_daily_profit_lock=False, max_open_positions=20, symbol_max_daily_losses=2).
  CHECK: .venv\Scripts\python.exe scratch/check_db_loss_limit.py
  EXPECT: symbol_max_daily_losses: 2

- [x] B3: Full regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: 43 passed

- [x] B4: Live engine execution logs for today (data/logs/alphadesk.log) analyzed and reported.
  CHECK: .venv\Scripts\python.exe scratch/inspect_live_db.py
  EXPECT: Trades TODAY (2026-11-03)

# Gates: Forensic Trade & Minute-by-Minute Session Audit (/unlazy)

OWNS: scratch/verify_forensic_gates.py, scratch/trade_evaluations_nov3.json, scratch/symbol_profiles_nov3.json, GATES.md

Scope: Complete forensic analysis of every trade and minute-by-minute session analysis for Nov 3 (and comparative audit with Nov 2), evaluating entry justification, timing, exit quality, stop/target management, execution gate compliance, counterfactual hold analysis, and evidence-backed root cause synthesis.

- [x] F1: Forensic trade ledger and minute-by-minute profiles for all 33 trades and 22 symbols verified.
  CHECK: .venv\Scripts\python.exe scratch/verify_forensic_gates.py
  EXPECT: FORENSIC GATES VERIFIED: All 33 trades and 22 symbol minute-by-minute profiles verified!

# Gates: TrendPullback Quality Shield & Macro Defense Remediation (/unlazy)

OWNS: backend/app/strategies/trend_pullback.py, backend/app/presets/active_settings.json, data/alphadesk.db, scratch/verify_trend_pullback_calibration.py, scratch/verify_nov3_counterfactual_remediation.py, GATES.md

Scope: Calibrate TrendPullback high-conviction parameters (min_er20=0.35, max_vol_z=0.80, min_wick_ratio=0.30), enforce macro levered ETF direction shield and mover bias protection, eliminate falling knife entries, preserve ORB baseline settings, and verify full non-regression.

- [x] C1: TrendPullback calibrated high-conviction parameters and active_settings verified.
  CHECK: .venv\Scripts\python.exe scratch/verify_trend_pullback_calibration.py
  EXPECT: TREND PULLBACK CALIBRATION VERIFIED: Strategy defaults and active_settings aligned!

- [x] C2: Counterfactual remediation confirms TQQQ macro short, SHOP gainer short, and CRWD falling knife long are eliminated.
  CHECK: .venv\Scripts\python.exe scratch/verify_nov3_counterfactual_remediation.py
  EXPECT: REMEDIATION VERIFICATION SUCCESSFUL: TQQQ macro short, SHOP counter-trend short, and CRWD falling knife long all blocked!

- [x] C3: Full regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: 43 passed

- [x] C4: Standard 3 Backtests (Run 4, Run 3, Run 1) executed and verified with positive cumulative net profit.
  CHECK: .venv\Scripts\python.exe scratch/verify_standard_3_results.py
  EXPECT: STANDARD 3 BACKTESTS VERIFIED: +$12,459.79 total profit across all suites!

# Gates: Backtest Anomaly Audit & Production Run Readiness (/unlazy)

OWNS: scratch/audit_backtest_anomalies.py, scratch/sync_and_verify_prod_settings.py, scratch/verify_prod_premarket_readiness.py, backend/app/presets/active_settings.json, data/alphadesk.db, GATES.md

Scope: Comprehensive anomaly audit across 765 backtest trades, sync paper risk configuration (disable profit lock, max_open_positions=20, symbol_max_daily_losses=2), reset previous-day session cooldowns, and confirm full pre-market readiness for today's live/paper session.

- [x] P1: Comprehensive anomaly audit of task-260 backtest execution logs confirms 0 unhandled exceptions, 0 catastrophic risk breaches (all trades within $300 risk ceiling), and valid execution telemetry.
  CHECK: .venv\Scripts\python.exe scratch/audit_backtest_anomalies.py
  EXPECT: P1 AUDIT PASSED: 765 trades audited across 3 benchmark suites. 0 exceptions, 0 risk breaches, 0 missing exits.

- [x] P2: Production risk parameters synchronized across active_settings.json and data/alphadesk.db (enable_daily_profit_lock=False, max_open_positions=20, symbol_max_daily_losses=2).
  CHECK: .venv\Scripts\python.exe scratch/sync_and_verify_prod_settings.py
  EXPECT: P2 VERIFICATION SUCCESS: All risk parameters and session state synchronized!

- [x] P3: Pre-market production readiness verified (clean session date 2026-11-04, empty cooldowns, all strategies registered and enabled).
  CHECK: .venv\Scripts\python.exe scratch/verify_prod_premarket_readiness.py
  EXPECT: P3 VERIFICATION SUCCESS: All pre-market production readiness checks confirmed!
