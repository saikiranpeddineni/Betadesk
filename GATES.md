# Gates: Dynamic Market-Regime Aware Bot Engine & 50-Stock Scanner Synthesis

OWNS: scratch/**, GATES.md, backend/app/core/scanner.py, backend/app/ai/regime.py, backend/app/core/engine.py, backend/app/presets/active_settings.json

Scope: Implement empirical regime performance analysis across all 3 bots, dynamic market-regime detection & strategy selection, 50-stock multi-strategy scanner enhancement, and zero-regression validation.

- [x] G1: Comprehensive empirical performance analysis of all 3 bots across Bull Trend, Bear Trend, Sideways Chop, and High Volatility across full DBs.
  CHECK: .venv\Scripts\python.exe scratch/verify_g1_regime_audit.py
  EXPECT: G1 VERIFICATION PASSED: All 3 bots mapped across 4 regimes with empirical win rates and PnL
  EVIDENCE: automatic-evidence=v1; definition-sha256=ae41b884fd4d8051b3f63f0eaf56438683ffbbed078c22b23922e282499ebe44; exit=0; EXPECT=matched; output-sha256=f6cad5584012689f66c0cdd8ee8a7617e57c5854f3e19da5b37fcc93431c794a; output-bytes=149; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] G2: Strategy Edge Matrix established mapping positive vs negative expectancy strategies per regime.
  CHECK: .venv\Scripts\python.exe scratch/verify_g2_strategy_matrix.py
  EXPECT: G2 VERIFICATION PASSED: Strategy expectancy matrix validated across regimes
  EVIDENCE: automatic-evidence=v1; definition-sha256=b85acd525d04dd62199cf8c2ab1532a9ca6be70199457b30b8916baadb6e9748; exit=0; EXPECT=matched; output-sha256=e7c603d1e10594fc0881adee47fcffac625a98c35930ccdae8b114dcb9be8562; output-bytes=171; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] G3: Scanner capacity expanded to 50 stocks with balanced sector diversity caps in `backend/app/core/scanner.py`.
  CHECK: .venv\Scripts\python.exe scratch/verify_g3_scanner_size.py
  EXPECT: G3 VERIFICATION PASSED: Scanner configured for 50 target symbols and sector diversity
  EVIDENCE: automatic-evidence=v1; definition-sha256=dc92460b80ef580acdef4aed839de8045c5b72ee38016a8142262ccfe2f5a06c; exit=0; EXPECT=matched; output-sha256=cbeab4ee0df32de58d5b64a65b1272d9ede18a451b521871ea186bf6fea79aba; output-bytes=87; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] G4: Multi-strategy candidate discovery implemented in `backend/app/core/scanner.py` with criteria for Breakouts, Mean Reversions, Trend Pullbacks, and Small-Cap Runners.
  CHECK: .venv\Scripts\python.exe scratch/verify_g4_multi_strategy_scanner.py
  EXPECT: G4 VERIFICATION PASSED: Multi-strategy scanner discovers candidates for all strategy types
  EVIDENCE: automatic-evidence=v1; definition-sha256=be6af6dac7043483ee20fe43846ee6563b205e3704d5c34384c069e20b785235; exit=0; EXPECT=matched; output-sha256=03850c2532a895b2e6ee57c8533da0f3f2832e1d5027326d6afb3a787eb3813b; output-bytes=133; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] G5: Dynamic Market Regime Selector implemented in `backend/app/ai/regime.py` and wired to `backend/app/core/engine.py`.
  CHECK: .venv\Scripts\python.exe scratch/verify_g5_dynamic_regime_selector.py
  EXPECT: G5 VERIFICATION PASSED: Dynamic regime selector dynamically configures strategies and risk parameters
  EVIDENCE: automatic-evidence=v1; definition-sha256=fbadd54fdb47212220ea5c35d0dd2e87663f4d27707fc6ab7015cd3d749e00c0; exit=0; EXPECT=matched; output-sha256=9a741562c910d8feeac5ac6b29b0f485f4da7607fd743f0135b114aac6b4b999; output-bytes=103; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] G6: Strategy edge gating wired to prevent running strategies in regimes where they historically underperform.
  CHECK: .venv\Scripts\python.exe scratch/verify_g6_strategy_edge_gating.py
  EXPECT: G6 VERIFICATION PASSED: Strategies accurately activate and deactivate by market regime
  EVIDENCE: automatic-evidence=v1; definition-sha256=5d3a6d61b93d47e2ad4e5b1e37f2afa3cdd20249e79e9f1ed9fb428302daa219; exit=0; EXPECT=matched; output-sha256=56621f52489519bc7ff758d2b840cc27a0260da39cf4c456ffc16615d80ea6cf; output-bytes=88; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries

- [x] G7: Full test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe scratch/verify_g7_regression_tests.py
  EXPECT: G7 VERIFICATION PASSED: All unit and strategy tests pass with 0 regressions
  EVIDENCE: automatic-evidence=v1; definition-sha256=f92bab84eaeb63f7e5b7394a527a6742436281f0832d05895b1032e24679de5b; exit=0; EXPECT=matched; output-sha256=f709cbde9f5fa79883e94d796cc9c10e191b39935fa1652c1548fa2efde03576; output-bytes=6343; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=33941c8ef8e1/57 entries
