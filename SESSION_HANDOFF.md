# SESSION HANDOFF — 2026-08-24 late evening (supersedes previous handoff)

## What this session was

User reported "bot very quiet". Investigation turned into a full diagnostic + repair day:
two live bots discovered running (intentional), morning loss post-mortem (-$638.67 across
6 trades on Betadesk), then a scanner/screener overhaul + Alpaca rate-limit fix.

## Live state right now

| Component | Status |
|---|---|
| Betadesk server | RUNNING, port **8788**, paper mode, alpaca broker/data, engine started |
| Alpha-Bot Master | RUNNING separately on port 8744 (user runs both intentionally; separate Alpaca account) |
| Open positions | FLAT at last check; equity ~$97,486 (paper, -$2.51% on day) |
| Frontend dist | Rebuilt multiple times — browser hard-refresh (Ctrl+F5) needed to see latest UI |

## Today's trading results (Betadesk) — see scratch/session_notes_2026-08-24.md

6 trades, 6 losses, realized -$638.67: AMD -194.40, MU#1 -208.03, TSLA -13.80,
NVDA -93.20, AAPL -52.02, MU#2(gap_and_go) -77.22.
Root causes: correlated late-chase shorts into one flush + stops sized off intraday ATR
(0.35–0.9%) vs 3–5% daily ranges + zero profit banking before 2R. Exits themselves were
validated correct by post-exit tape. Full forensics + timeline in session notes.

## Fixes deployed today (all verified live)

### Risk / config
1. **Daily-loss ceiling bug**: RISK_CEILING_MAX_DAILY_LOSS_PCT default 1.0 silently clamped UI
   updates. `.env` now has `RISK_CEILING_MAX_DAILY_LOSS_PCT=3.0`; max_daily_loss_pct=3.0 live.
2. All cooldowns set to 1 min via API: symbol_cooldown_minutes=1, cooldown_minutes=1,
   strategy_cooldown_minutes=1 (symbol_cooldown_escalation still true).
3. ml_confidence_threshold lowered 0.62 → 0.52 (model AUC only 0.55).

### Settings UI (frontend)
4. Added fields: Strategy cooldown minutes, Strategy loss streak limit, Symbol cooldown minutes.
5. Save now warns when backend silently clamps values to policy ceilings.
   Files: frontend/src/components/SettingsModal.tsx, types.ts. Rebuilt into dist.

### Scanner / screener overhaul
6. **Mover fallback** (`scanner.py::_snapshot_fallback_movers`): Alpaca screener endpoint 404s
   on free plan → one batched snapshot call over FALLBACK_UNIVERSE (~148 liquid names),
   top-10 gainers/losers injected per scan, same 15-min TTL as screener path.
7. **BOT_EXTRA_POOL dead code fixed**: CANDIDATE_POOL was computed BEFORE the flag extended
   SYMBOL_POOL. Reordered → pool 41 → 50. start.ps1 exports BOT_EXTRA_POOL=1 (+ BOT_RUNNER_LADDER=1).
8. **Live movers bypass size filters**: candidates tagged source=live/static in Stage1;
   live movers skip min_price & liquidity floors in BOTH scanner._stage1 and
   risk.manager.evaluate_entry (via risk.live_mover_symbols synced by engine).
   Policy per user: screener inputs are never restricted by price/size — penny stocks eligible.
9. **Open-position protection**: _refresh_watchlist unions broker.positions() into watchlist.
   Before, data.poll(watchlist) meant Stage2 dropping a held symbol orphaned its strategy exits.
10. **Quote freshness guard** in mover fallback (skip snapshots >5 min old).
11. **UI mover tags**: quotes payload carries `mover` field ("gainer"/"loser"/"gap");
    Watchlist.tsx renders ▲G/▼L/⇪GAP badges + styles.css classes.

### Alpaca rate-limit root cause fix
12. **Batched data fetches**: poll() was 1 request/symbol/tick (~14 × every 5s ≈ 170 req/min!).
    Added `get_bars_multi()` (alpaca-py native multi-symbol StockBarsRequest = 1 HTTP call);
    DataManager.poll() and warmup() now batch (150-min window trimmed to 120 bars;
    4-day window trimmed to 800 bars). DataProvider base has loop-fallback default.
    Poll load ~170 → ~10 req/min. Morning "too many requests" errors eliminated (verified 0 after boot).

## Verification evidence (17:19–17:40 UTC)
- pool=50 · [MoverFallback] 106→110 candidates → 10 gainers + 10 losers each scan
- [Stage1] Evaluating 65 symbols (50 static + 15 live) → watchlist gained LCID, LUNR, RKLB
- [Scanner] Live movers (size-filters exempt): 15 syms synced to risk manager
- Quotes carry mover tags; batched poll: 0 errors, tick advancing, 14/14 quotes streaming
- Tests: 100/100 pass (backend/tests minus backtest)

## CRITICAL gotchas (learned today)
1. TWO bots run simultaneously by user choice — NEVER shut down Master (port 8744).
2. Engine never auto-starts after server boot/restart — POST /api/engine/start {"mode":"paper"}
   or press Start in UI. Restarting clears in-memory cooldowns/streaks.
3. .env does NOT load into os.environ — launcher flags must be exported in start.ps1
   (pydantic Settings DOES read .env itself though — ceilings etc. work from .env).
4. Policy ceilings silently clamp risk settings above caps (config.py model_post_init);
   raise RISK_CEILING_* in .env + restart to allow higher values.
5. Backend restart required for python code changes; browser hard-refresh for UI changes
   (dist is rebuilt by `npm run build` in frontend/).

## Optional next steps (not built, user aware)
1. Port Master's DiscoveryCoordinator: full-universe discovery via free Alpaca assets API
   (batched, request-budgeted, daily-deterministic shuffle) — supersedes static FALLBACK_UNIVERSE.
2. MarketRiskAggregator fail-closed regime gate (Master's MarketRiskState NORMAL→PANIC).
3. Watchlist TTL retention (scanned symbols linger N scans instead of instant drop).
4. Trade-logic fixes from post-mortem (recommended before next live day):
   - orb: require entry within ~1 ATR of OR boundary/VWAP (stop chasing exhausted moves)
   - partial profit at +1R instead of waiting for 2R scale-out (kills round-trips)
   - consider daily-range ATR for stop sizing instead of intraday-bar ATR

## Key files touched today
backend/app/core/scanner.py · core/engine.py · risk/manager.py · data/alpaca_data.py ·
data/base.py · data/manager.py · app/config.py (read-only reference) ·
frontend/src/components/{SettingsModal,Watchlist}.tsx · types.ts · styles.css ·
start.ps1 · .env · scratch/session_notes_2026-08-24.md

## Test command
`.venv\Scripts\python.exe -m pytest backend/tests --ignore=backend/tests/test_backtest.py`
