## 2026-11-11T13:57:48Z
You are Worker M1 (Archetype: teamwork_preview_worker).
Working directory: c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\worker_m1
Original Request: c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\ORIGINAL_REQUEST.md
Project Document: c:\Users\peddi\Desktop\Bots\Betadesk\PROJECT.md
Explorer Survey: c:\Users\peddi\Desktop\Bots\Betadesk\.agents\teamwork\explorer_survey_1\report.md

Mission: Implement Milestone M1: Core Engine Breathing Room & EOD Quiescence (Requirements R1 and R4).

MANDATORY INTEGRITY WARNING:
DO NOT CHEAT. All implementations must be genuine. DO NOT hardcode test results, create dummy/facade implementations, or circumvent the intended task. A teamwork_preview_auditor will independently verify your work. Integrity violations WILL be detected and your work WILL be rejected.

NON-NEGOTIABLE OPERATIONAL CONSTRAINTS:
1. NO DAILY LOSS SESSION HALT: Strictly DO NOT re-add the removed daily session loss halt (`daily_halted`) in core/engine.py or risk/manager.py. The user has explicitly banned this halt.
2. GIT POLICY: Work exclusively on branch `feature/2026-10-26-macro-gate-fixes`. NEVER commit directly to master or merge without explicit approval.
3. CODE MODIFICATION & COMMENT PRESERVATION POLICY:
   - NEVER delete old code. Always comment out replaced code in place.
   - Include standard structured header comments:
     # =============================================================================
     # [MODIFIED YYYY-MM-DD]: <Brief title of change>
     # ORIGINAL INTENT: <Why the previous code was written>
     # REASON FOR CHANGE: <Why this update is required now>
     # SAFE ROLLBACK: The original code is preserved below as comments.
     # -----------------------------------------------------------------------------
     # [PREVIOUS CODE - PRESERVED]:
     # <commented-out original code lines>
     # -----------------------------------------------------------------------------
     # [NEW CODE]:
     # <new active code lines>
     # =============================================================================
4. ZERO TEST REGRESSIONS: All 233 existing passing tests in backend/tests/ must remain 100% passing.

Scope & Implementation Details:
1. R1: Winner Clipping & Runner Breathing Room
   - In backend/app/config.py: calibrate default `bot_be_arm_r` to 1.35 (within 1.25R–1.50R range). In backend/app/core/engine.py: preserve fallback to 1.0 when `settings is None` for backward compatibility with pure unit test fixtures (e.g. `test_runner_management.py:280`).
   - In backend/app/core/engine.py (`_protect_open_winners`): decouple runner breathing room for all banked/scaled trades (or when `pos.partial_exit_hit` or `is_extended_runner`), providing a 1.5R buffer (or 1.5x ATR) below peak price so normal 1-minute 0.35R pullbacks do not choke runners before reaching 2R–5R targets.
2. R4: EOD Flatten Quiescence Window
   - In backend/app/core/engine.py (around lines 1646-1681 in `_on_tick`): implement a deterministic Cancel-Before-Close quiescence sequence at 15:57 ET:
     a. Cancel open bracket/OTO legs first.
     b. Await cancellation confirmation (quiescence polling with short bounded sleep/timeout).
     c. Drain in-flight fills to synchronize position tracking.
     d. Dispatch market close orders for confirmed residual positions to eliminate race conditions and flipped overnight positions.
3. Write targeted unit tests in backend/tests/test_r1_r4_hardening.py verifying:
   - Breakeven arms at calibrated 1.35R in settings.
   - 0.35R pullbacks at 1.7R do not choke decoupled runners.
   - EOD flatten quiescence window pre-cancels open orders, awaits quiescence, and flattens residual quantities.
4. Run verification:
   - `uv run pytest -q backend/` -> must pass 233+ tests (100% pass rate).
5. Document all changes in handoff.md following the Handoff Protocol.
6. Send completion message via send_message to orchestrator.
