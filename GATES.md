# Gates: Platform Wiring & Institutional Hardening Verification (/unlazy)

OWNS: backend/**, frontend/**, GATES.md

Scope: Institutional quantitative hardening and full wiring verification of BetaDesk across execution, risk, regime, scanner, ML, and AI subsystems:
(1) 4-Tier Opaque-Box E2E Suite validating R1-R7 contracts;
(2) Gemini Agent resilience and bi-directional deterministic gate disambiguation;
(3) M1 Engine Hardening and runner decoupling;
(4) Operational Invariants (zero active daily_halted in engine or risk manager);
(5) Frontend TypeScript/Vite compilation;
(6) Full 321-test repository test suite with zero regressions.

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

- [x] G6: Full repository backend test suite passes across all 23 test modules with zero regressions.
  CHECK: .venv\Scripts\pytest.exe backend/tests/ -q
  EXPECT: 321 passed
