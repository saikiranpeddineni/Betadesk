# BetaDesk Hardening Project Plan

## High-Level Roadmap

### Phase 0: Survey & Discovery
- Spawn 3 parallel Explorers to map the codebase, inspect relevant files for R1-R7, check git branch status, baseline test status (233 tests), and frontend build status.
- Explorer 1 Focus: Core Engine & EOD Execution (R1, R4, R7 in `backend/app/core/engine.py`).
- Explorer 2 Focus: Market Regime, Concordance Gate & Scanner (R2 in `backend/app/ai/regime.py` & `engine.py`, R5 in `backend/app/core/scanner.py`).
- Explorer 3 Focus: Portfolio Tracker & ML Pipelines (R3 in `backend/app/portfolio/tracker.py`, R6 in `backend/app/strategies/pipeline.py` & `backend/app/ai/model.py`).
- Consolidate findings into `PROJECT.md` at root.

### Phase 1: Dual Track Launch
- Track A (E2E Testing Track): Spawn E2E Test Writer / Orchestrator to establish test harness, baseline, and Tiers 1-4 opaque-box tests according to requirements.
- Track B (Implementation Track): Decompose implementation into milestones with clear interface contracts and strict policy enforcement.

### Phase 2: Milestone Iteration Loops (M1 - M6)
- M1: Winner Clipping & Runner Breathing Room + EOD Quiescence (R1, R4).
- M2: Macro Tape Concordance Gate (R2).
- M3: Portfolio Tracker Provenance & Partial Fill Fix (R3).
- M4: Scanner ADV Liquidity & Freshness (R5).
- M5: Warmup Signal Confirmation & ML Platt Calibration (R6).
- M6: Monolith Concurrency & Performance Hardening (R7).
Each milestone follows: Explorer -> Worker -> Reviewers (2) -> Challengers (2) -> Forensic Auditor -> Gate.

### Phase 3: Final Integration & Adversarial Hardening (M7)
- Run full test suite (all 233 baseline tests + new unit tests + E2E suite).
- Adversarial challenge and edge-case verification.
- Frontend build validation (`npm run build --prefix frontend`).
- Final forensic audit across all changed files for comment preservation & invariant adherence.
- Final handoff report to Sentinel.
