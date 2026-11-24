# Gates: Platform Wiring & Institutional Hardening Verification (/unlazy)

OWNS: backend/**, frontend/**, GATES.md

Scope: Institutional quantitative hardening and full wiring verification of BetaDesk across execution, risk, regime, scanner, ML, and AI subsystems:
(1) 4-Tier Opaque-Box E2E Suite validating R1-R7 contracts;
(2) Gemini Agent resilience and bi-directional deterministic gate disambiguation;
(3) M1 Engine Hardening and runner decoupling;
(4) Operational Invariants (zero active daily_halted in engine or risk manager);
(5) Frontend TypeScript/Vite compilation;
(6) Cross-Bot Parity & Peak Runner Restoration (VwapReversion range trigger, 1.5 ATR defense hurdle, dynamic bar evaluation, unconstrained sector capacity, Rsi2Reversion deactivation);
(7) Full test suite across all test modules with zero regressions;
(8) AlphaBot Institutional BB Squeeze Parity (0.15 percentile coil, 1.0 vol_z, 0.2 ATR buffer, $5 price floor, anti-falling knife, 3.5% minimum profit floor, 0.5 ATR economic gate).

- [x] G1: 4-Tier Opaque-Box E2E Suite validates R1-R7 interface contracts and scenarios.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_e2e_opaque_suite.py -q
  EXPECT: 82 passed

- [x] G2: Gemini Agent Council timeout resilience and bidirectional deterministic gate disambiguation.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_gemini_agent.py -q
  EXPECT: 21 passed

- [x] G3: M1 Engine Hardening (runner breathing room and 15:57 ET EOD Cancel-Before-Close quiescence window).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_r1_r4_hardening.py -q
  EXPECT: 3 passed

- [x] G4: Operational Invariants: Zero active daily session loss halts in engine.py or manager.py.
  CHECK: .venv\Scripts\python.exe -c "import re; eng = open('backend/app/core/engine.py', 'rb').read().decode('utf-8', errors='ignore'); rm = open('backend/app/risk/manager.py', 'rb').read().decode('utf-8', errors='ignore'); assert 'self.daily_halted = True' not in '\n'.join([l for l in rm.splitlines() if not l.strip().startswith('#')]); assert 'self.risk.daily_halted' not in '\n'.join([l for l in eng.splitlines() if not l.strip().startswith('#')]); print('INVARIANTS VERIFIED: ZERO active daily_halted in engine or risk manager!')"
  EXPECT: INVARIANTS VERIFIED: ZERO active daily_halted in engine or risk manager!

- [x] G5: Frontend TypeScript & Vite compilation succeeds with 0 errors.
  CHECK: npm run build --prefix frontend
  EXPECT: built in

- [x] G6: Cross-Bot Parity & Peak Runner Restoration: VwapReversion range trigger, 1.5 ATR defense hurdle, dynamic bar evaluation, unconstrained sector capacity, and Rsi2Reversion deactivation.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_quant_cross_bot_parity.py -q
  EXPECT: 9 passed

- [x] G7: Full repository backend test suite passes across all test modules with zero regressions.
  CHECK: .venv\Scripts\pytest.exe backend/tests/ -q
  EXPECT: 344 passed

- [x] G8: AlphaBot bb_squeeze parity with 15th percentile coil, institutional volume expansion, 0.2 ATR buffer, $5 price floor, anti-falling knife, and 3.5% profit target floor.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_quant_cross_bot_parity.py -k "bb_squeeze" -q
  EXPECT: 2 passed

- [x] G9: AlphaBot PullbackRearm continuation parity (3-bar digestion, EMA9 volume reclaim, 0.5 ATR economic gate) and inverse ETF universe expansion (NVD, MSTZ, PLTD, SPCX, CRWV, PATH, GDX).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_pullback_rearm_parity.py -q
  EXPECT: 3 passed

- [x] G10: Option 2 Volume-Confirmed Idiosyncratic Noon Breakouts (vol_z >= 1.2 or mover_bias bypasses lunch block up to 13:30 ET, while low-volume chop remains strictly blocked).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_orb_noon_option2.py -q
  EXPECT: 2 passed

- [x] G11: Alpaca Broker Strategy Provenance & Parent Order Linking (bracket child fills inherit parent strategy e.g. orb, bear_momentum and reason stop_loss/take_profit).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_bracket_child_strategy_provenance" -q
  EXPECT: 1 passed

- [x] G12: ORB Short Breakdown Zero-Volume Quarantine (short_volume_z_min >= 0.5 blocks low-volume counter-trend trap entries).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_short_zero_volume_quarantine" -q
  EXPECT: 1 passed

- [x] G13: ORB 3-Tier Regime Target Expansion (3.5R in confirmed TREND_UP/DOWN, 0.75R in chop regimes).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_3tier_regime_targets" -q
  EXPECT: 1 passed

- [x] G14: Dynamic High-Conviction Sizing Expansion (expands risk allocation on high confidence >= 0.80 setups while preserving loss bounds).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_high_conviction_sizing_expansion" -q
  EXPECT: 1 passed
