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

# Gates: ORB RTH Isolation, Premarket Pollution Elimination & Opening Window Defense (/unlazy)

OWNS: backend/app/strategies/events.py, backend/app/strategies/orb.py, GATES.md, scratch/verify_orb_rth_isolation.py, scratch/verify_nov4_replay_elimination.py

Scope: Isolate Opening Range calculation in events.py and orb.py to Regular Trading Hours (09:30-16:00 ET), eliminate premarket bar pollution, enforce 09:45 ET incubation boundary for ORB, and verify non-regression across existing unit and regression tests.

- [x] R1: events.py and orb.py isolate RTH (09:30-16:00 ET) bars and require len(rth_df) >= 15 before computing ORB levels.
  CHECK: .venv\Scripts\python.exe scratch/verify_orb_rth_isolation.py
  EXPECT: ORB RTH ISOLATION VERIFICATION PASSED: Premarket pollution eliminated, 09:45 ET incubation enforced, true RTH 15m range verified!

- [x] R2: Strategy unit tests and upgrades pass with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_strategies.py backend/tests/test_strategy_upgrades.py
  EXPECT: 23 passed

- [x] R3: Core risk and execution regression test suites pass with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: 43 passed

- [x] R4: Replay on live Nov 4 bars confirms 0 premature whipsaw signals generated during 09:30-09:44 ET on NVDA, MU, and INTC.
  CHECK: .venv\Scripts\python.exe scratch/verify_nov4_replay_elimination.py
  EXPECT: ALL 4 PREMATURE NOV 4 WHIPSAW TRADES (NVDA short, MU short, INTC short) CONFIRMED ELIMINATED!

# Gates: Volatility-Aware Stop Sizing & Parabolic Blow-Off Protection (/unlazy)

OWNS: backend/app/strategies/orb.py, backend/app/ai/gemini_agent.py, backend/app/brokers/alpaca.py, GATES.md, scratch/verify_orb_stop_cushion.py, scratch/verify_mrna_post_climax_gate.py, scratch/verify_alpaca_partially_filled_cleanup.py

Scope: Calibrate volatility-aware stop geometry for high-priced stocks in ORB (CAT fix), eliminate post-climax blow-off rollover chasing in Gemini Quant Council (MRNA fix), and auto-cancel stale partially-filled entry remnants in Alpaca broker (PLTR fix).

- [x] S1: ORB stop geometry incorporates volatility and price-scaled minimum cushion (>=0.75% for stocks >=$500) preventing 1-minute noise stop-outs.
  CHECK: .venv\Scripts\python.exe scratch/verify_orb_stop_cushion.py
  EXPECT: ORB STOP CUSHION VERIFICATION PASSED: High-priced stock volatility cushion verified!

- [x] S2: Deterministic quant council rejects long ORB entries if session peak extended >4.0 ATR above VWAP (preventing catching post-climax fading traps).
  CHECK: .venv\Scripts\python.exe scratch/verify_mrna_post_climax_gate.py
  EXPECT: MRNA POST-CLIMAX GATE VERIFICATION PASSED: Exhausted blow-off tops rejected, normal breakouts approved!

- [x] S3: Alpaca broker update_stop_loss auto-cancels partially filled entry remnants to unencumber position shares for broker-side stop placement.
  CHECK: .venv\Scripts\python.exe scratch/verify_alpaca_partially_filled_cleanup.py
  EXPECT: ALPACAPARTIALFILL CLEANUP VERIFICATION PASSED: Stale partially filled entries auto-cancelled to unlock stop placement!

- [x] S4: Full regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: 43 passed

# Gates: UI Position Stop & Target Enrichment (/unlazy)

OWNS: backend/app/brokers/alpaca.py, backend/app/core/engine.py, backend/app/api/routes.py, GATES.md, scratch/test_position_enrichment.py, scratch/verify_ui_stops_targets.py

Scope: Enrich positions in AlpacaBroker, TradingEngine._publish_positions, and GET /api/positions with live resting stop orders, active synthetic stops, lot intent, and strategy take-profit targets so the Positions table never shows blank/dash values.

- [x] U1: AlpacaBroker.positions queries open orders and populates stop_loss and take_profit on Position domain objects.
  CHECK: .venv\Scripts\python.exe scratch/verify_ui_stops_targets.py --broker
  EXPECT: U1 BROKER POSITIONS ENRICHMENT VERIFIED

- [x] U2: TradingEngine._publish_positions and GET /api/positions enrich payloads with _active_stops and strategy targets.
  CHECK: .venv\Scripts\python.exe scratch/verify_ui_stops_targets.py --engine
  EXPECT: U2 ENGINE & API POSITIONS ENRICHMENT VERIFIED

- [x] U3: Full regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_strategies.py backend/tests/test_strategy_upgrades.py backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: 66 passed

# Gates: Forensic Midday Drawdown Analysis (INTC, SNOW, LRCX) & Profit Preservation (/unlazy)

OWNS: scratch/audit_midday_drawdown_forensics.py, scratch/audit_macro_squeeze_correlation.py, scratch/audit_profit_lock_and_reentry.py, GATES.md

Scope: Comprehensive forensic investigation into how session P&L retreated from peak ~$1,000 to $300-$400, analyzing the specific mechanics, timing, macro index squeeze, extension traps, and re-entry policies on INTC, SNOW, LRCX, and RKLB.

- [x] D1: Forensic audit reconstructing session equity curve, peak P&L ($790.12 realized, >$1,000 unrealized), and exact trade losses for INTC, SNOW, LRCX, and RKLB.
  CHECK: .venv\Scripts\python.exe scratch/audit_midday_drawdown_forensics.py
  EXPECT: MIDDAY FORENSIC AUDIT COMPLETE

- [x] D2: Macro correlation audit proving SPY staged a +$5.54 (+0.73%) midday short squeeze (11:28-11:55 ET) directly clashing with bottom-tick short entries in LRCX, SNOW, and INTC.
  CHECK: .venv\Scripts\python.exe scratch/audit_macro_squeeze_correlation.py
  EXPECT: MACRO SQUEEZE CORRELATION AUDIT COMPLETE

- [x] D3: Risk policy audit quantifying the impact of disabled daily profit lock (giveback protection) and zero-minute win cooldown on INTC re-entry churn.
  CHECK: .venv\Scripts\python.exe scratch/audit_profit_lock_and_reentry.py
  EXPECT: PROFIT LOCK AND REENTRY AUDIT COMPLETE

# Gates: Midday Drawdown Prevention & Banked Profit Protection (/unlazy)

OWNS: backend/app/strategies/orb.py, backend/app/ai/gemini_agent.py, backend/app/risk/manager.py, scratch/verify_midday_exhaustion_gate.py, scratch/verify_winner_midday_protection.py, GATES.md

Scope: Implement midday (11:30-13:30 ET) breakdown/breakout stretch exhaustion gate (cap at 3.0 ATR from VWAP) and winning ticker midday rest gate (protecting banked profits from midday churn), and verify full regression suite.

- [x] M1: Midday stretch exhaustion gate in ORB and Gemini Quant Council rejects midday entries >3.0 ATR from VWAP (eliminating bottom-tick flush shorts like LRCX and late flushes like SNOW).
  CHECK: .venv\Scripts\python.exe scratch/verify_midday_exhaustion_gate.py
  EXPECT: MIDDAY EXHAUSTION GATE VERIFIED

- [x] M2: Prior intraday winner midday rest gate protects banked winners (>=1.0R or >=$100) from lunch chop re-entries (eliminating INTC #6 -$293 loss at 12:03 ET).
  CHECK: .venv\Scripts\python.exe scratch/verify_winner_midday_protection.py
  EXPECT: WINNER MIDDAY PROTECTION VERIFIED

- [x] M3: Full regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_strategies.py backend/tests/test_strategy_upgrades.py backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py
  EXPECT: 66 passed

# Gates: Root Cause Investigation of Nov 5 Loss Trades (/unlazy)

OWNS: scratch/nov5_trade_audit.json, scratch/nov5_market_analysis.json, scripts/audit_nov5_trades.py, GATES.md

Scope: Quantitative forensic and architectural root cause investigation of all Nov 5 loss trades (NET, QQQ, NBIS, MU, COST, MRVL, CRWD, META, PEP, CL, ACN) in compliance with Engineering Analysis and unlazy completion discipline.

- [x] L1: Extract, parse, and verify all Nov 5 trade records and engine log events into structured audit dataset.
  CHECK: .venv\Scripts\python.exe scripts/audit_nov5_trades.py --mode extract
  EXPECT: L1 EXTRACTION COMPLETE: ALL NOV 5 TRADES EXTRACTED AND VERIFIED
  EVIDENCE: Extracted 37 trades and 58 orders from alphadesk.db and alphadesk.log into scratch/nov5_trade_audit.json.

- [x] L2: Quantify market regime, macro index whip (QQQ/SPY), reversal inflection points, and trade mechanics.
  CHECK: .venv\Scripts\python.exe scripts/audit_nov5_trades.py --mode analyze
  EXPECT: L2 ANALYSIS COMPLETE: MARKET REGIME AND WHIPSAW ANALYSIS VERIFIED
  EVIDENCE: Analyzed 27 target trade lifecycles across 11 tickers and mapped market regime inflection points into scratch/nov5_market_analysis.json.

- [x] L3: Full 10-phase Chief Software Architect & Quant Research Lead forensic post-mortem report.
  EVIDENCE: Delivered comprehensive 10-phase engineering analysis diagnosing Class A offline reconciliation order-pairing bug (-$1,092.79 phantom losses) and Class B 10:55-11:18 ET macro V-reversal whipsaw (-$1,424.25 real losses).

# Gates: Fix Offline Reconciliation, Selling Climax Trap & Profit Giveback Protection (/unlazy)

OWNS: backend/app/core/engine.py, backend/app/ai/gemini_agent.py, backend/app/risk/manager.py, backend/app/presets/active_settings.json, data/alphadesk.db, GATES.md, scratch/verify_fifo_reconciliation.py, scratch/verify_selling_climax_gate.py, scratch/verify_profit_lock_protection.py

Scope: Implement true FIFO lot-matching in offline reconciliation to eliminate phantom trades, implement selling climax / capitulation exhaustion gate in Gemini Quant Council to prevent bottom-tick shorting into macro squeezes, fix RiskManager trailing giveback protection to permanently lock intraday profits and prevent giving back $2.5k-$3k peaks, and synchronize production settings.

- [x] K1: FIFO lot-matching in TradingEngine._reconcile_offline_executions verified with zero phantom trades.
  CHECK: .venv\Scripts\python.exe scratch/verify_fifo_reconciliation.py
  EXPECT: FIFO RECONCILIATION VERIFICATION PASSED: ZERO PHANTOM TRADES PRODUCED
  EVIDENCE: Verified chronological FIFO lot matching over 44 Nov 5 orders; generated exactly 12 legitimate trades and 0 phantom inverted trades.

- [x] K2: Selling Climax / Capitulation Washout Gate in Gemini Quant Council verified to reject bottom-flush shorts.
  CHECK: .venv\Scripts\python.exe scratch/verify_selling_climax_gate.py
  EXPECT: SELLING CLIMAX GATE VERIFICATION PASSED: FLUSH SHORTS REJECTED, CLEAN BREAKDOWNS PRESERVED
  EVIDENCE: Verified selling climax exhaustion gate correctly rejects META (-7.2 ATR) and QQQ (-8.1 ATR) bottom flushes while approving clean breakdowns.

- [x] K3: RiskManager profit lock and trailing giveback protection verified to halt session and lock profits at peak.
  CHECK: .venv\Scripts\python.exe scratch/verify_profit_lock_protection.py
  EXPECT: PROFIT LOCK VERIFICATION PASSED: PEAK PROFIT PROTECTED AND GIVEBACK CAPPED
  EVIDENCE: Verified trailing giveback floor locks at $1,625 when peak is $2,500 and triggers daily halt on drawdowns below floor.

- [x] K4: Full regression test suite passes with zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py backend/tests/test_strategies.py backend/tests/test_strategy_upgrades.py
  EXPECT: 66 passed
  EVIDENCE: All 66 risk, cooldown, stop ratchet, scanner, and strategy test cases passed with zero errors.

# Gates: 5-Session Midday Bleed Remediation & Profit Maximization Calibration (/unlazy)

OWNS: backend/app/core/engine.py, backend/app/presets/active_settings.json, backend/app/risk/manager.py, data/alphadesk.db, scratch/verify_midday_bleed_remediation.py, GATES.md

Scope: Calibrate ORB entry cutoff time to 11:00 AM ET and enable block_lunch=True to eliminate midday false breakout churn, re-enable RiskManager trailing profit lock to secure peak intraday gains, synchronize runtime database, and verify complete test suite non-regression.

- [x] R1: Engine and preset calibration verified with ORB entry cutoff at 11:00 AM ET and block_lunch=True.
  CHECK: .venv\Scripts\python.exe scratch/verify_midday_bleed_remediation.py
  EXPECT: ALL REMEDIATION VERIFICATION CHECKS PASSED: 100% COMPLETE
  EVIDENCE: Verified ORB cutoff calibrated to 11:00 AM ET and lunch chop block active across engine and active_settings.json.

- [x] R2: Runtime SQLite database (data/alphadesk.db) verified synchronized with 11:00 AM cutoff and block_lunch.
  CHECK: .venv\Scripts\python.exe scratch/verify_midday_bleed_remediation.py
  EXPECT: ALL REMEDIATION VERIFICATION CHECKS PASSED: 100% COMPLETE
  EVIDENCE: Verified strategies and paper:strategies in alphadesk.db synchronized to 11:00 AM cutoff and block_lunch=True.

- [x] R3: RiskManager universal trailing profit lock verified to arm and halt session on excessive giveback.
  CHECK: .venv\Scripts\python.exe scratch/verify_midday_bleed_remediation.py
  EXPECT: ALL REMEDIATION VERIFICATION CHECKS PASSED: 100% COMPLETE
  EVIDENCE: Verified trailing floor triggers daily halt at $1,625 when peak profit was $2,500, protecting banked capital.

- [x] R4: Complete regression test suite passes with 100% success and zero regressions.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_risk.py backend/tests/test_panic_exit_and_cooldown_fixes.py backend/tests/test_stop_ratchet_and_scanner_fixes.py backend/tests/test_peak_preservation.py backend/tests/test_strategies.py backend/tests/test_strategy_upgrades.py backend/tests/test_penny_stocks_and_afternoon_activity.py
  EXPECT: 83 passed
  EVIDENCE: All 83 unit and regression test cases across risk, cooldowns, ratchets, strategies, and peak preservation passed with zero errors.

- [x] R5: OpeningRangeBreakout strategy verified with native Regime-Adaptive Continuation & Lunch Chop Block.
  CHECK: .venv\Scripts\python.exe -m pytest backend/tests/test_penny_stocks_and_afternoon_activity.py -v
  EXPECT: 10 passed
  EVIDENCE: Verified native block_lunch (11:45-12:45 ET) and macro trend continuation (allowing extensions up to 13:30 ET only under SPY directional trend alignment) in ORB strategy, confirmed 10/10 tests passing.









