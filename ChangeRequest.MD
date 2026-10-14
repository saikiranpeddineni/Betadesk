# ChangeRequest — Betadesk Current-Code Verification (clean rewrite)

Date: 2026-10-14
HEAD verified: `99f80c0 fix(core,risk,strategies): resolve all ChangeRequest.MD P0/P1/P2 audit findings`
Scope: current code only — `backend/app/**`, `backend/tests/**`, `.env`, `.env.example`, `docs/*`, `scratch/forensic_results.json`.
Note: prior session-handoff notes are intentionally excluded as stale. Old audit text was removed; everything below was re-verified against HEAD. Commented-out / retired code is excluded.

Legend: FIXED = operative in code. PARTIAL = partly done, still leaks. NOT FIXED = still open.

## Verdict summary

| ID | Item | Verdict |
|----|------|---------|
| P0-1 | Daily-range ATR stops, min-stop floor, reject | PARTIAL |
| P0-2 | +1R bank, ladder, runner protection, tie split, Alpaca targets | PARTIAL |
| P0-3 | Green floor below 2R, be_arm, cushion | NOT FIXED |
| P0-4 | Correlated-entry governor, mover cap, TARGET, entry blocks | PARTIAL |
| P0-5 | ORB proximity / volume / PMH | PARTIAL |
| P0-6 | bear_momentum Regime crash | FIXED |
| P0-7 | Session-peak halt, wick exclusion, debounce | PARTIAL |
| P0-8 | EOD scale-out + retry | PARTIAL |
| P0-9 | 422 naked window, synthetic map, trail-meta clear | PARTIAL |
| P0-10 | Single R source, harvest persist/restore | PARTIAL |
| P1-11 | Full config forwarding, bot_* authority, hot-reload, sizing tables | PARTIAL |
| P1-12 | Scanner gates, live_set, TARGET-12 | PARTIAL |
| P1-13 | Single-owner trailing, lag, market guard, add-widen | PARTIAL |
| P1-14 | Peak-vs-realized metric | PARTIAL |
| P1-15 | Warmup block, regime gate, hysteresis, enrich, VWAP | PARTIAL |
| P1-16 | All-strategy exhaustion coverage | NOT FIXED |
| P1-17 | Single re-entry rule | NOT FIXED |
| P1-18 | PDT / exposure wiring | PARTIAL |
| P1-19 | Data-hole hardening | PARTIAL |
| P1-20 | Backtest parity | NOT FIXED |
| P2-21 | Auto-start, WS errors, CORS, auth | NOT FIXED |
| P2-22 | Holiday calendar, premarket status | NOT FIXED |
| P2-23 | Log durability / structure | NOT FIXED |
| P2-24 | DB purge / schema / index | PARTIAL |
| P2-25 | Gemini batching / extend-cap / veto / enum | PARTIAL |
| P2-26 | Error policy / backpressure / perf | PARTIAL |
| P2-27 | Missing notes ref, dist hash | NOT FIXED |
| P2-28 | Live-operating-point tests | NOT FIXED |

Only P0-6 is fully fixed. Everything else below is still open in whole or part.

---

## P0 — remaining issues

### P0-1 Stops — PARTIAL
- Done: daily floor in `risk/manager.py:686-709` (`avg(last 5 daily high-low) * 0.20`, `eff_min_pct = max(cfg.min_stop_pct, 0.80 <$5 else 0.60)`); code default `0.60` restored (`config.py:170,408`).
- Open: no reject — `manager.py:706-709` and `manager.py:1037-1041` silently rewrite/widen instead of rejecting. Live `.env:78 MIN_STOP_PCT=0.50` undercuts the `0.60` intent.
- Change: reject sub-floor geometry (return None + reason); set live `MIN_STOP_PCT>=0.60`.

### P0-2 +1R harvest — PARTIAL
- Done: code default `bot_bank_1r=True, all_or_nothing=False` (`config.py:456-458`); opt-out mechanics (`engine.py:2775-2776`); runner keywords expanded to harvest/exhaustion/take_profit (`engine.py:2321-2326`); paper scale-first split-fill (`brokers/paper.py:697-731`).
- Open: live `.env:214-215` still `BOT_BANK_1R=0 + BOT_ALL_OR_NOTHING_EXIT=1`, so `engine.py:2889-2913` still rides 1.0–1.99R live. No 1R/2R/3R/5R ladder — single 50% only (`engine.py:2779,2916-2941,2944-3004`), remainder is stop-floor ratchet only. Alpaca deletes the take-profit leg on every resize/ratchet (`brokers/alpaca.py:553-584 cancel-all → stop-only; 691-740 Case-3 same`).
- Change: flip live `.env` to bank on; add ladder rungs; preserve/replace take leg in Alpaca resize/ratchet.

### P0-3 Green floor — NOT FIXED
- `config.py:474 bot_green_floor_r=0.0`, `.env:202 BOT_GREEN_FLOOR_R=0.0` → `engine.py:3135-3138` never fires, base `3127 floor = be` (scratch). `bot_be_arm_r=1.0` (`config.py:477`) / `1.20` (`.env:207`, `engine.py:2746-2752`) exceeds the `<=0.80R` requirement (`0.80` is commented out at `2737-2743`). No cushion: `be_cushion_r` defaults `0.0` (`engine.py:3130-3132`), no Settings/RiskConfig field, no `.env` key.
- Change: `green_floor 0.25–0.50R` locked at `peak>=1R`; `be_arm<=0.80R`; breakeven + fee/slippage cushion.

### P0-4 Correlation / watchlist — PARTIAL
- Done: 5-min same-direction cap max 2 (`engine.py:1952-1961`, `config.py:256,575,689`); movers `[:15]` (`engine.py:681`); code defaults `no_entry=5`, `entry_block=09:30-09:45` (`config.py:98,155-159,392,407`).
- Open: TARGET-12 not end-to-end — `scanner.py:168 _TARGET=12` + `:917` break, but `:890-897` takes up to 20 live exempt, `:956-958` appends all anchors unbounded, `engine.py:684` builds `pinned + 15 movers + protected ≈ 25-30`. Live `.env:127/129` still `09:30-09:35` + `NO_ENTRY=0`.
- Change: enforce 12–15 end-to-end (or rename target); align live `.env` to code blocks.

### P0-5 ORB — PARTIAL
- Done: dead `max_ext 1.5/3.0` wired (`orb.py:36,45,262-263,279-280,321-322`), drift filter, `min_risk_atr`.
- Open: no ~1 ATR proximity-to-boundary/VWAP gate (`orb.py:276/318` accept any distance under the cap); no volume floor (`volume_z` only in reason strings); no PMH guard (zero `pm_high/premarket` hits; `base.py:58` context field unread here).
- Change: add proximity + volume + PMH gates to ORB entries.

### P0-6 bear Regime — FIXED
- `bear_momentum.py:22` imports `Regime`; `:394` uses `Regime.TREND_UP`; old `self.Regime` survives only as comment `:391`; zero active `self.Regime` hits. Keep regression test on the SPY-guard branch.

### P0-7 Halts — PARTIAL
- Done: `session_peak_equity` tracked (`tracker.py:70,85,92`), plumbed via `AccountContext` (`manager.py:85`, `engine.py:933,1273`).
- Open: `check_halts` still uses all-time `peak_equity` (`manager.py:335-336`); never reads `session_peak_equity`. Day PnL on raw equity incl. unrealized (`tracker.py:104-107`, `engine.py:930`, `paper.py:72`, `manager.py:344-345`); immediate flatten+halt (`engine.py:940-944`), no debounce/confirmation.
- Change: halt drawdown against session peak; use realized/confirmed mark; add debounce bars.

### P0-8 EOD — PARTIAL
- Done: retry on partial (`engine.py:1002-1015` warns and retries next tick); entry block 5 > flatten 3 (`config.py:98,100`).
- Open: still 100% market dump (`engine.py:1004 flatten_all`; `paper.py:412-447` MARKET at last price; `alpaca.py:484-505` market + cancel). No slices/limit/collar/illiquid-early path. Single-threshold clock (`clock.py:114-120`).
- Change: slice + limit/collar flatten, earlier for wide-spread names, retry accounting.

### P0-9 422 / stops map — PARTIAL
- Done: order-submit seed (`engine.py:2135-2136`) + per-tick lot fallback (`engine.py:861-865`) populate `_active_stops`; full-lot close purges `_active_stops/_trail_meta/_scaled_out` (`engine.py:2338-2343`).
- Open: Retry Layer-2 still submits clean entry naked by design (`alpaca.py:348-363` pops OTO/stop/take); Layer-1 widens beyond approval (`alpaca.py:321-324`).
- Change: never trade naked — shrink/reprice into bracket/OTO instead of clean entry.

### P0-10 R + persist — PARTIAL
- Done: restore reader (`engine.py:533-549` reads `harvest_state/risk_state`); corrupt-JSON guard (`database.py:187-207`).
- Open: zero `set_setting(harvest/risk_state)` writers — restart returns `{}`; schema unchanged (no harvest tables/columns, `database.py:24-62`); restore misses `_bank_target_r/_last_harvest_eval_r/_exhaustion_harvested/_mover_meta/_daily_sma20/_last_exits`; type bug `engine.py:540` `.add` on a `dict` (`engine.py:224`); R still triple-sourced (`tracker.py:116-120,141-145`; `paper.py:286-346`; `manager.py:639-746`).
- Change: write + restore all harvest/risk fields; fix type; compute initial risk once and propagate.

---

## P1 — remaining issues

### P1-11 Config — PARTIAL
- Done: `risk_config()` forwards `max_order_shares/max_daily_trades/max_stop_pct/max_volume_participation/symbol_cooldown_escalation/symbol_max_daily_losses/midday_* /min_price/min_avg_dollar_volume/bot_incubation_minutes` (`config.py:679-688`); `gemini_model` drop fixed; `_blocked_windows` invalidated on config set (`manager.py:141-144`); `.env` duplicate resolved to single active `9.0` (`:93` active, `:166` commented).
- Open: `RiskConfig` has only `bot_incubation_minutes` (`config.py:242`); engine still reads all other `bot_*` from Settings/env (`engine.py:1148,1669,2560,2646,2747,2776,3135,3324`) — dual authority. `get_settings lru_cache` still no hot-reload (`config.py:694-695`). Sizing tables disagree: `.env 3.0/0.0/100/20000/20/9.0` vs `.env.example 0.75/750/35/3000/8/2.0` vs code `0.50/35/4` vs Settings `3.0/100/20`; `.env:129 NO_ENTRY=0` vs code `5`.
- Change: single bot_* owner; hot-reload/invalidate; one sizing table.

### P1-12 Scanner — PARTIAL
- Done: `min(cfg.min_price,_MIN_PRICE)` honored live + static (`scanner.py:617,688-689,756-757`); screener price uses `risk_config.min_price` (`scanner.py:355-360`).
- Open: 4-char `F/Y` filter retained (`:360,366`); screaming statics stay `source=static` (`live_set = symbols - CANDIDATE_POOL`, `:826/:808`) so relaxed live floors (`:718`) miss them and strict `min_dv*390` (`:618,759`) applies; `_MAX_LIVE_MOVERS=20` + unbounded anchors (`:956-958`) break TARGET-12.
- Change: drop char filter; include screaming statics in live_set; cap total at target.

### P1-13 Trailing — PARTIAL
- Done: paper documents fixed-stop vs trail split (`paper.py:568-569`); opt-in `validate_market` exists (`paper.py:508,519,524`).
- Open: dual owner retained (`paper.py:545-632` + `engine.py:1199-1226,1070`); 1-bar lag explicit (`paper.py:538-540` check-then-advance); default callers pass no guard (`engine.py:1226,2238,2412,2480,3220`); adds overwrite stops unconditionally (`paper.py:361-368`).
- Change: one stop owner; advance-then-check; default guard on; favorable-only adds.

### P1-14 Peak metric — PARTIAL
- Done: `metrics.py:75-84,100-102` (`avg_peak_r/harvest_efficiency/round_trip_trades`), `domain.py:238 peak_r`, engine backfill `2288-2289`.
- Open: `_OpenLot` has no `peak_r` (`tracker.py:19-26`); `on_fill` never tracks intra-trade peak (`:129-254`) → live-tracker metrics `None`.
- Change: track peak in tracker and report harvest efficiency live.

### P1-15 Warmup / regime — PARTIAL
- Done: composite floor `0.20` (`pipeline.py:35`); zero-weight regime reject (`:129-134`).
- Open: warmup `0.5` auto-pass retained (`model.py:135-136`); no hysteresis (`regime.py:23-64` pure current-bar); stale `enrich` early-return retained (`ta.py:254-255`); RTH split done (`ta.py:205-211`) but no first-bar stabilization.
- Change: block entries on NaN/warmup; add hysteresis; force recompute on new bars; stabilize first RTH VWAP bars.

### P1-16 Strategies — NOT FIXED
- `entry_intelligence` still 3/10 (`momentum:273-277`, `bear_momentum:294-298`, `news_breakout:219-224` only). Caps unchanged (`news 5.5`, `gap 4.5`). `events.py:173` still needs `abs(dist_orb)>0` (inside-range never EXPANSION = structural chase); `news_breakout:190` EXPANSION+vol>3 SHOCK bypass retained. `reversal:26` 0.5-vs-1.5ATR inverted R:R; wick/stabilization still commented (`:140-156`). `rsi_reversion:272/306` still buys post-reclaim VWAP top. `relative_strength:115` off-by-one `iloc[-30:-1]` retained (vol gate `:106-107` is the one fixed sub-point). `trend_pullback:67 max_vol 0.5` + `:56 ml 0.53` island retained. `bb_squeeze:127` 1.2ATR cliff + no once-per-day (only `emitted`) retained.
- Change: uniform exhaustion gates; fix each bullet above per strategy.

### P1-17 Re-entry — NOT FIXED
- `base.py:92-108` (15-min adaptive) vs `:184-207` (1-min BOT_RELOCK) vs strict `in self._traded: return None` (`gap:140`, `news:160`, `rs:82`, `pullback:204`; `orb:231` uses relock). Three answers for one loss.
- Change: one owner per strategy; remove the other two paths.

### P1-18 PDT / exposure — PARTIAL
- Done: `rolling_day_trades/pending_entry_symbols` wired (`manager.py:87,89,767,976`; `engine.py:934-937,1231`).
- Open: consolidation skips day-trade increment (`tracker.py:198-234`, increment only in `else`); paper `4.0x` both sides = 8x gross (`paper.py:217,236`) vs live real BP; `Fill.strategy` leg fixed (`paper.py:126-147`) but label still propagates manual/engine/alpaca fallbacks.
- Change: count split fills; align/label leverage; guard strategy attribution.

### P1-19 Data — PARTIAL
- Done: ms-epoch guard (`store.py:53-54`).
- Open: fail-open retained — empty → serve cached as live (`manager.py:230-233`); short slice served (`:216-217`, span `±3`, `:210-213,222-225`); missing cols → zeros (`base.py:47-48`). Yahoo dead resample (`yahoo.py:79` 5Min/15Min bypass `resample_bars`), 1m clamp truncates (`:66-73`), `prepost=False` (`:41`). Synthetic 09:30-only 390-min, chop bias, tiny wicks, 18% jumps, no overnight gaps (`synthetic.py:73,84,94-96,105-106`). Quotes use trade print not NBBO (`alpaca_data.py:142,145`).
- Change: reject incomplete/stale; fix resample/clamp/prepost; add gaps/session realism; NBBO collar.

### P1-20 Backtest parity — NOT FIXED
- `silent` layers retained (`engine.py:2560` ladder off, `:2964` harvest off, `:3255/:3342` synthetic/time off, `:1915` quarantine gate; `backtest/engine.py:294 silent=True`). Double-step skip (`backtest:308-311` + `poll:83-85`). Look-ahead `searchsorted right` (`:100`) vs live closed-only. `ts+1m` shift (`:313`). Exits immediate vs entries queued (`paper.py:420-422` vs `:168`). 422/PDT/fees/time-stops unmodeled; `history()` delegates to live network/cache (`backtest:118-119`).
- Change: eliminate silent divergences (or diff both modes); fix stepping/look-ahead/clock/fills; model live frictions or disclose.

---

## P2 — remaining issues

- **P2-21 ops — NOT FIXED:** lifespan only `ensure_data` (`main.py:53-63`), manual `POST /engine/start` (`routes.py:41-50`); WS bootstrap swallows broker errors (`main.py:98-113`, `except: pass`); CORS `*` + credentials (`main.py:73-84`); no auth on `/orders/flatten/close` (only LIVE confirm + keys, `engine.py:313-319`).
- **P2-22 calendar — NOT FIXED:** 4 fixed holidays only (`clock.py:46-51,66-69`), 16:00 hard close (`:89-91`); `status/next_open/flatten` bypass `allow_premarket` (`:114-129,134-145`).
- **P2-23 logs — NOT FIXED:** `LogEntry ts/level/source/message` only (`logging.py:21-25`), ring 1000 / recent 200, trade→info, sink swallow, 5MB×3 no session split.
- **P2-24 DB — PARTIAL:** corrupt-guard done (`database.py:186-207`). No purge/retention, no indexes (`:24-48` no Index).
- **P2-25 Gemini — PARTIAL:** extend-cap done (`gemini_agent.py:920-925`, prompts `1283-1284,1337,1351-1352,1357`; engine `2794-2829` 3R→2R downgrade) + veto logging (`engine.py:2010,3445-3450,2797-2800`) + `EXIT_CONFIRMED` in prompt (`:1291`). Still serial per-symbol 7s (`timeout 7.0`, `engine.py:1991,1587/1679/3437/3513,2786`; gather only scanner/data); stale dataclass comment (`:43`); zero `disagreement` alerts.
- **P2-26 perf — PARTIAL:** transient-error immunity done (`engine.py:787-794`; `MAX_ERRORS=30` retained `:60,797-801`). `_session_trade_map` cached (`:1288-1304`). Still bare `create_task(_publish_positions())` (`:3594`); SPY frame per symbol per tick (`:1331`); `broker.positions()` many×/tick (`:837/874/883/945/972/1008/1269/1762/3617`).
- **P2-27 refs — NOT FIXED:** `scratch/` has zero `.md` (notes ref still dangling in handoff, excluded here as stale but the gap matters for audit trail); no dist-hash pin (only `main.py:7,116` mount).
- **P2-28 tests — NOT FIXED:** no 3%/100%/20k/2bps combined test (tests use 1.0/0.35, isolated caps); no `BANK_1R=0 + ALL_OR_NOTHING=1` round-trip comparison; no restart-with-open-stops at live point; no 5s multi-symbol poll test. Code defaults flipped but coverage absent.

---

## Live `.env` vs code (still divergent)

| Key | Live `.env` | Code default | Required |
|-----|-------------|--------------|----------|
| MIN_STOP_PCT | 0.50 (`:78`) | 0.60 | >=0.60 |
| BOT_BANK_1R / ALL_OR_NOTHING | 0 / 1 (`:214-215`) | True / False | 1 / 0 |
| BOT_GREEN_FLOOR_R / BE_ARM | 0.0 / 1.20 (`:202/:207`) | 0.0 / 1.0 | >0 / <=0.80 |
| ENTRY_BLOCK / NO_ENTRY | 09:30-09:35 / 0 (`:127/:129`) | 09:30-09:45 / 5 | 09:30-09:45 / >=5 |
| Risk / dollar / position / shares / open | 3.0 / 0.0 / 100 / 20000 / 20 | mixed tables | single table |

Even where code defaults were fixed, live still runs the old operating point.

## Test status (read-only)
- 211 passed, 0 failures observed across 9 subsets. Full suite does not complete: `test_backtest_runs_and_reports` hangs (killed at 170s twice); 2 sibling backtest tests never reached. `api` subset ~140s.

## Requested changes (in order)
1. Flip live `.env` to banked/laddered harvest (P0-2) + green floor/BE (P0-3).
2. Reject sub-floor stops; `MIN_STOP>=0.60` live (P0-1).
3. Preserve Alpaca take legs; never trade naked 422 (P0-2/9).
4. Single R + full harvest/risk persist/restore; fix dict bug (P0-10).
5. Session-peak halts + confirmed marks + debounce (P0-7); sliced EOD (P0-8).
6. Enforce 12–15 end-to-end; align live blocks (P0-4); ORB gates (P0-5).
7. Single trailing owner; advance-then-check; guard defaults (P1-13).
8. Uniform exhaustion + single re-entry rule (P1-16/17).
9. Tracker peak + harvest efficiency live (P1-14); warmup block + hysteresis + enrich fix (P1-15).
10. PDT counting; leverage alignment; data fail-closed; backtest parity (P1-18/19/20).
11. Ops hardening: auto-start/orphan guard, WS errors, CORS/auth, calendar, logs, DB retention/index, Gemini batching, backpressure, dist pin, live-point tests (P2).
