# Gates: Calibrate & Deploy Recommended Strategy Expansions (/unlazy)

OWNS: scratch/**, GATES.md, backend/app/strategies/gap_and_go.py, backend/app/strategies/bear_momentum.py, backend/app/ai/regime.py, backend/app/presets/active_settings.json, data/alphadesk.db

Scope: Implement recommended production enhancements from forensic backtest and live trade analysis: (1) Enable GapAndGo calibrated to 10:45 ET morning drive cutoff to eliminate midday gap-fade losses; (2) Enable BearMomentum with strict SPY bull-trend short guard and DynamicMarketRegimeEngine coupling; (3) Synchronize active_settings.json and alphadesk.db; (4) Validate performance across standard 3 backtests; (5) Verify 100% regression test pass.

- [x] M1: Forensic audit validates trade characteristics and failure modes across database and backtest trades.
  CHECK: .venv\Scripts\python.exe scratch/verify_forensic_trade_audit.py
  EXPECT: M1 FORENSIC TRADE AUDIT VERIFIED
  EVIDENCE: automatic-evidence=v1; definition-sha256=cfec978da091f1e227d1ad968b524787ab24fea299bd53e445efb42aa834a6db; exit=0; EXPECT=matched; output-sha256=064a7e292e7a16ec8fcc625c6e178a5b08811eaad2b282e2520062247a15ae72; output-bytes=128; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] M2: GapAndGo strategy calibrated with 10:45 ET cutoff, enabled in code, preset, and database.
  CHECK: .venv\Scripts\python.exe scratch/verify_gap_and_go_calibration.py
  EXPECT: M2 GAP AND GO CALIBRATION VERIFIED
  EVIDENCE: automatic-evidence=v1; definition-sha256=962605f6f9039a7283829c60b6a3588ab24a2b4e34c94c02af79fb64096c5c36; exit=0; EXPECT=matched; output-sha256=909b610710c44e3a75caf3f605189fddfb6fc2ebaa32512294de8fdbf3d3bd13; output-bytes=299; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] M3: BearMomentum macro SPY bull guard fixed and DynamicMarketRegimeEngine routing verified.
  CHECK: .venv\Scripts\python.exe scratch/verify_bear_momentum_regime_coupling.py
  EXPECT: M3 BEAR MOMENTUM REGIME COUPLING VERIFIED
  EVIDENCE: automatic-evidence=v1; definition-sha256=c27aa6acd13b56fa62c615261ce9efe9d6471d333eab9eb2ec20f70f7d4180a9; exit=0; EXPECT=matched; output-sha256=db8bd384425990aacf89fb3e2ad011785104bf9939e6d6344439ad8bed464780; output-bytes=378; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] M4: Standard 3 Backtests executed with calibrated strategy suite, demonstrating improved performance.
  CHECK: .venv\Scripts\python.exe scratch/verify_calibrated_backtest_performance.py
  EXPECT: M4 CALIBRATED BACKTEST PERFORMANCE VERIFIED
  EVIDENCE: automatic-evidence=v1; definition-sha256=065cb65344ebc0c15c264b4033ba40162d90fa2019556a99e79168fffc15a968; exit=0; EXPECT=matched; output-sha256=8ff0d73c47725023c1c42acfe42c16581c0512f0eca4e2378c160985c58aa1a7; output-bytes=342; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] M5: Full core regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py backend/tests/test_peak_preservation.py backend/tests/test_strategies.py backend/tests/test_strategy_upgrades.py backend/tests/test_penny_stocks_and_afternoon_activity.py
  EXPECT: 83 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=f1796e6949af5cb52af1e2275867aaf75b6e1e966c3fe841e55c90215411b778; exit=0; EXPECT=matched; output-sha256=66ac0297dfd1815fdcc014c76fbb292b27abe1718892223559f9ab532a2223a6; output-bytes=1045; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

````markdown
# Historical Completed Gates Archive (Preserved for Audit)

# Gates: Strategy Expansion Benchmark Suite Across All 3 Backtests (/unlazy)
OWNS: scratch/**, GATES.md
Scope: Execute the 3 standard benchmark suites (Run 4, Run 3, Run 1) across 6 configurations.
- [x] S1_HIST: Benchmark harness for strategy expansion created and parameter loading verified.
- [x] S2_HIST: Run 4 (11 Syms, 5 Days) benchmark executed across all 6 configurations.
- [x] S3_HIST: Run 3 (19 Syms, 14 Days) benchmark executed across all 6 configurations.
- [x] S4_HIST: Run 1 (22 Syms, 14 Days) benchmark executed across all 6 configurations.
- [x] S5_HIST: Full comparative metrics matrix generated and verified.
- [x] S6_HIST: Core regression test suite passes with zero regressions.
````
