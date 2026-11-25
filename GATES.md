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
  EVIDENCE: automatic-evidence=v1; definition-sha256=3214e4d9ce5b7140f69e403803cb897f89db493432ff9591783974e72708d2a9; exit=0; EXPECT=matched; output-sha256=c892fd27f04f36bbbc7685d8a35b3ed1bef47b02dad2ce18322d1595a7d53962; output-bytes=182; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G2: Gemini Agent Council timeout resilience and bidirectional deterministic gate disambiguation.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_gemini_agent.py -q
  EXPECT: 21 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=7d1bafdace1fa81ab877d32f82badfa3b4b936e3ddf03b2834599514bdac79db; exit=0; EXPECT=matched; output-sha256=d107d4d7c83fc714d43b0f772cc843b2602b0a8a8b9f917860e582f0aebfbb26; output-bytes=382; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G3: M1 Engine Hardening (runner breathing room and 15:57 ET EOD Cancel-Before-Close quiescence window).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_r1_r4_hardening.py -q
  EXPECT: 3 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=d62c0a16c0e8d813272e9a8a4f031f37e81e1c620e6f1db5c069a95a7c3a639f; exit=0; EXPECT=matched; output-sha256=b632eb4b402d52de48059cf2ed27c39eaadb22b69252ff769d862682103f00c9; output-bytes=100; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G4: Operational Invariants: Zero active daily session loss halts in engine.py or manager.py.
  CHECK: .venv\Scripts\python.exe -c "import re; eng = open('backend/app/core/engine.py', 'rb').read().decode('utf-8', errors='ignore'); rm = open('backend/app/risk/manager.py', 'rb').read().decode('utf-8', errors='ignore'); assert 'self.daily_halted = True' not in '\n'.join([l for l in rm.splitlines() if not l.strip().startswith('#')]); assert 'self.risk.daily_halted' not in '\n'.join([l for l in eng.splitlines() if not l.strip().startswith('#')]); print('INVARIANTS VERIFIED: ZERO active daily_halted in engine or risk manager!')"
  EXPECT: INVARIANTS VERIFIED: ZERO active daily_halted in engine or risk manager!
  EVIDENCE: automatic-evidence=v1; definition-sha256=2455bc23209dccaa5fa8eacba83d688cf6f194b006551952173057a7d1345575; exit=0; EXPECT=matched; output-sha256=3130994f415acacb68a1a9379e9160db4678001eaad3f804780c9da2804adf6e; output-bytes=74; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G5: Frontend TypeScript & Vite compilation succeeds with 0 errors.
  CHECK: npm run build --prefix frontend
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=f8811b9e5ae078f0be2ec402b1c3f6fbb9a5f68d8f35aab823651aed39724325; exit=0; EXPECT=matched; output-sha256=6e2990b477fc96ff0fbf15cecc97921dbed33e456feab19ac98a924a257cc0a9; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G6: Cross-Bot Parity & Peak Runner Restoration: VwapReversion range trigger, 1.5 ATR defense hurdle, dynamic bar evaluation, unconstrained sector capacity, and Rsi2Reversion deactivation.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_quant_cross_bot_parity.py -q
  EXPECT: 9 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=7499c463b1d8d314f94ccfc5a2a17446f9a22332deca62e93f2513ae95665afc; exit=0; EXPECT=matched; output-sha256=c42ac1cd152a0b2939ab169431772dda22be2a5c46b666148e95c5990be1cf67; output-bytes=100; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G7: Full repository backend test suite passes across all test modules with zero regressions.
  CHECK: .venv\Scripts\pytest.exe backend/tests/ -q
  EXPECT: 349 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=3716151d0e44c64e951f0f597d3fd857f4d2d41bf8b1b618efcaad9dc5e5975f; exit=0; EXPECT=matched; output-sha256=5379aaba21352d5cc080de30bfc854c3c324aea59142e8230adb3826e486a43f; output-bytes=1751; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G8: AlphaBot bb_squeeze parity with 15th percentile coil, institutional volume expansion, 0.2 ATR buffer, $5 price floor, anti-falling knife, and 3.5% profit target floor.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_quant_cross_bot_parity.py -k "bb_squeeze" -q
  EXPECT: 2 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=4ef6efca1628bdc47b3209f326eb8041d8fca2e6fe1b9041963ff4b419d47552; exit=0; EXPECT=matched; output-sha256=96bae94c258e8a0cb584e0a98fcf520d09453ba6ed2312678e5f7f7867377dde; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G9: AlphaBot PullbackRearm continuation parity (3-bar digestion, EMA9 volume reclaim, 0.5 ATR economic gate) and inverse ETF universe expansion (NVD, MSTZ, PLTD, SPCX, CRWV, PATH, GDX).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_pullback_rearm_parity.py -q
  EXPECT: 3 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=1152d318e151447ba240d670d2b06e3e30842b4c388d996b5c2c432a57c1b9f3; exit=0; EXPECT=matched; output-sha256=603b1a324e6a4775c6100fc0f449b04382e3c38abd43b6e0e0619ed154b34463; output-bytes=100; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G10: Option 2 Volume-Confirmed Idiosyncratic Noon Breakouts (vol_z >= 1.2 or mover_bias bypasses lunch block up to 13:30 ET, while low-volume chop remains strictly blocked).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_orb_noon_option2.py -q
  EXPECT: 2 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=54c342b297b7901dbf2d18c4a859dc501468820b4561c4cf2056e6c221453aa2; exit=0; EXPECT=matched; output-sha256=7994ba6e618c029ed595e4a1809c05158405568a8878bc44db8ba7f30aebd0b5; output-bytes=100; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G11: Alpaca Broker Strategy Provenance & Parent Order Linking (bracket child fills inherit parent strategy e.g. orb, bear_momentum and reason stop_loss/take_profit).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_bracket_child_strategy_provenance" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=6ebac599cae70e8f50c08465cf4b46c023a62404cea361b66707c1a43c0ef480; exit=0; EXPECT=matched; output-sha256=4d0afb37a1939f1ebc322e5ccf13a14e36d3fb9cd901b06f3d6cdc4ccac07a5f; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G12: ORB Short Breakdown Zero-Volume Quarantine (short_volume_z_min >= 0.5 blocks low-volume counter-trend trap entries).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_short_zero_volume_quarantine" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=e5d4709368ec13adadb41415d905b1536ae09394d809540456376decfae14fa5; exit=0; EXPECT=matched; output-sha256=d52023612566361eca5f69cd2fcb23c0283469dcbe72ca9318dfaa99a2e2edd6; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G13: ORB 3-Tier Regime Target Expansion (3.5R in confirmed TREND_UP/DOWN, 0.75R in chop regimes).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_3tier_regime_targets" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=bf70f82b334e9b69183d0a12bd38a752bd1e299ae5ef5592907aa61a133a6dcc; exit=0; EXPECT=matched; output-sha256=71fbd132085775065d317a08b665c11f9160c657de1e6401d3e2d480d2767df2; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G14: Dynamic High-Conviction Sizing Expansion (expands risk allocation on high confidence >= 0.80 setups while preserving loss bounds).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_forensic_parity_fixes.py -k "test_high_conviction_sizing_expansion" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=19751f70491e5acc463889bc067c18f22a69b90cf5113a73924dc94a98e3c9cc; exit=0; EXPECT=matched; output-sha256=ebdbfa5928c1f3bd2e46a6858d2ca0fc1eaa50cd5859811e76c82519a956e16f; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G15: Scanner Full-Universe Discovery enabled by default in live mode with liquid dollar-volume filter and 15-minute intraday cache refresh.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_alphabot_profit_and_nopanic_parity.py -k "test_scanner_full_discovery_default_and_cache_ttl" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=90a20a29b5d4de8e2ff8d636917cb33faf72c9c88858f9eeeff1b768fe6bee02; exit=0; EXPECT=matched; output-sha256=185cb902f0ca9a3284196de084621982bfa015f81c7eca4e3f003e97475a9007; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G16: Uncapped Runner Brackets omit hard broker take_profit on runner_strategies when enable_native_bracket_targets is False.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_alphabot_profit_and_nopanic_parity.py -k "test_runner_strategies_omit_hard_bracket_take_profit" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=e4aa3b833a9f9da3e81e43fdc642cbd4cdca4456a5283c99f3faf868e806404f; exit=0; EXPECT=matched; output-sha256=27698655984b42274636d368abaaf0325d13480c262ddb37e38f3f3326e31780; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G17: Runner Scale-Out Target defaults to +2.0R (holds 100% shares through +1.2R and scales out at +2.0R).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_alphabot_profit_and_nopanic_parity.py -k "test_hold_full_size_until_2r_scale_out" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=6f1ab60bc19f2f24dfcdfa4f51688c0881526e359acf1f7a95080fecc849cb34; exit=0; EXPECT=matched; output-sha256=262772f95f4d7ab35ec2eefd008b1d429bf8f2190c63eae9bf09da871e9b9e41; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G18: Anti-Panic Mode blocks 10m VWAP dead-money cuts and green/flat time-stop cutouts, only cutting deeply stalled losers.
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_alphabot_profit_and_nopanic_parity.py -k "test_anti_panic_blocks_early_and_green_time_cuts" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=00d2d8f384d053ff71dbd4f9e975503cd1efc3250c6f471d8d9695c16a37c6ca; exit=0; EXPECT=matched; output-sha256=52a03cecd5feeb15c1166ad228473b2fdbc33145865b1c001618678ee41f8a3a; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G19: Anti-Panic Consolidation Guard (1.0 ATR cushion up to 0.50R) and Universal Runner Breathing Room (1.5x ATR trail on runner_strategies).
  CHECK: .venv\Scripts\pytest.exe backend/tests/test_alphabot_profit_and_nopanic_parity.py -k "test_anti_panic_consolidation_and_runner_breathing_room" -q
  EXPECT: 1 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=b95ea8fb10d44eb1d0047ea59ce0ca8c730d1ae5e97840161547fdfe0942a5bd; exit=0; EXPECT=matched; output-sha256=a110d4db58a6035e690267ca3be6e200b3bb3f0f68a152e94f79e9750b0a06aa; output-bytes=114; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries

- [x] G20: Full backend test suite passes with zero regressions after all AlphaBot profit & anti-panic parity changes.
  CHECK: .venv\Scripts\pytest.exe backend/tests/ -q
  EXPECT: 349 passed
  EVIDENCE: automatic-evidence=v1; definition-sha256=3716151d0e44c64e951f0f597d3fd857f4d2d41bf8b1b618efcaad9dc5e5975f; exit=0; EXPECT=matched; output-sha256=23896f901d5d9bc458f6f4082fac1ad64959a6512d4d0db0c90dc6b35aed92bd; output-bytes=1727; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=9e8b76fe17e0/55 entries
