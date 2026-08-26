# Betadesk Trade Session Notes â€” 2026-08-24 (live log, continuously updated)

Server: port 8788, paper mode, alpaca broker/data. Engine start 13:20 UTC (9:20 ET).
Session type: **tech flush open** â€” MU -5%, AMD -3% from open, TSLA -3%, INTC gap-down; AAPL chop (0.9% range).

---

## Timeline

| Time (UTC / ET) | Event |
|---|---|
| 13:20 | Server boot; warmup 800 bars/symbol OK; watchlist 13 static syms |
| 13:21 | Pre-open scan: Stage1 7/41 passed (gap_movers=3, losers=4); Stage2 selected NVDA,MU,QQQ,AMZN,AAPL,SPY |
| 13:30:28 | **Alpaca rate-limit error**: AAPL bars failed "too many requests" (also MSFT 13:30:44) |
| 13:36/13:51/14:06/14:21 | Scanner cycles (~15 min): MU flagged -5.3% loser each cycle |
| 13:53:15 | TRADE 1: SELL 54 AMD @ 452.85 (orb), stop 456.21 |
| 14:01:09 | TRADE 2: BUY 78 AAPL @ 312.65 (orb), stop 311.56 |
| 14:03:14 | TRADE 3: SELL 27 MU @ 890.25 (orb), stop 897.89 |
| 14:09:05 | TRADE 4: SELL 69 TSLA @ 353.91 (rsi2_reversion), stop 355.31, TP 352.23 |
| 14:15:10 | TSLA CLOSED @ 354.11 â†’ **-$13.80** ("RSI(2) normalized to 21"), 6-min hold |
| 14:17:13 | TRADE 5: SELL 117 NVDA @ 208.96 (orb), stop 209.72 |
| 14:20:24 | Alpaca rate-limit again: QQQ bars failed |
| 14:21:48 | MU STOPPED OUT @ 897.95 â†’ **-$208.03**; 30-min MU cooldown armed; loss streak 1 |

## Per-trade forensics

### AMD short @452.85 (orb) â€” worst-pattern exhibit
- Entry 5.70 BELOW VWAP, within 1.4pt of LOD 451.42 â†’ sold an exhausted leg
- MFE +$77 (minutes after fill) â†’ MAE -$151 â†’ oscillating around stop
- Fate: stop 456.21 (-$181) vs VWAP-cross thesis exit, whichever first
- No profit banking before 2R target ($446.13) â†’ full round-trip of +$77

### AAPL long @312.65 (orb) â€” clean-entry exhibit
- Only trade WITH fresh structure: genuine break above OR-top 312.11, above VWAP
- Risk only $85 (0.35%); stop sits just above rising VWAP (floor beneath thesis)
- MFE $42 so far; needs 314.83 for half-scale-out; healthiest position

### MU short @890.25 (orb) â€” STOPPED OUT -$208.03
- Most stretched entry of day: 14.89 below VWAP mid-waterfall (-5% already done)
- Stop 0.86% away on a stock doing 5% ranges â†’ noise bait
- Path: +$61 â†’ -$174 (80% to stop!) â†’ recovered to -$93 â†’ killed on next push
- Slippage on stop fill trivial ($0.06) â€” plumbing works

### TSLA short @353.91 (rsi2_reversion) â€” fast-exit exhibit
- Legit setup: RSI(2) overbought spike < VWAP + red reversal bar + stabilization
- Exited on its own edge expiry in 6 min for -$13.80. Design worked.

### NVDA short @208.96 (orb) â€” late-chase fingerprint repeat
- Break below OR-low but 1.63 past VWAP, move already aged; MFE $40 / MAE $51 early

## Patterns identified

LOSSES (AMD, MU):
1. **Late chase**: all losers entered AFTER the morning collapse finished (1.6â€“14.9pts beyond VWAP). EXPANSION+acceptance confirmation lags the move.
2. **Stops sized off intraday-bar ATR too tight** for traded volatility (0.35â€“0.86% risk vs 3â€“5% daily ranges).
3. **No partial-profit before 2R** â†’ open gains round-trip (AMD +$77 â†’ negative).
4. **Correlated cluster**: 4 shorts in same selloff within 16 min (9:53â€“10:17 ET); one rebound hits all at once.

PROFITS / CORRECT BEHAVIOR (TSLA, AAPL):
1. Fresh-structure entries hold up better than chases.
2. Fast thesis-exits cap damage (TSLA -$13.80).
3. Risk plumbing solid: server-side stops fire, slippage minimal, cooldowns arm, sizing consistent ~1% equity/trade.

## Config snapshot (from /api/settings + /api/strategies)
risk_per_trade_pct=1.0 Â· max_open_positions=4 Â· max_daily_loss_pct=1.0 Â· ml_confidence_threshold=0.62 Â· symbol_cooldown=30m(escalating) Â· flatten 15:55 ET Â· no_entry last 30min
orb: cutoff 12:30ET, atr_stop_mult 2.0, reward_risk 2.0, drift filter ON (Â±1% SMA20 band)
rsi2: entry 5/95, exit 70/30, RR 1.5, skip VOLATILE regime, stabilization required

## Open questions / watch items
- [ ] Does AMD die by stop or by VWAP-cross?
- [ ] Does AAPL reach 314.83 half-scale + breakeven lock?
- [ ] Any more rate-limit errors degrading bar feeds?
- [ ] Will engine add more correlated shorts if slots free?

---
## Live validation updates

### UPDATE 1 â€” 14:30â€“14:31 UTC (10:30 ET): SHORT CLUSTER WIPED OUT
- AMD STOPPED @ 456.45 â†’ **-$194.40** ($0.24 slippage over 456.21 stop)
- NVDA STOPPED @ 209.76 â†’ **-$93.20** ($0.04 slippage)
- **Risk governor fired**: "orb has 3 consecutive losses â€” pausing for 30 min"
  (strategy_consecutive_loss_limit=3 worked exactly as designed; orb blocked until ~15:01 UTC / 11:01 ET)
- Only survivor: AAPL long (+$27 at time of update), thesis intact above VWAP


### UPDATE 2 â€” 15:08â€“15:22 UTC: AAPL ROUND-TRIP COMPLETED; NEW MU SHORT
- AAPL long CLOSED @ ~311.98 â†’ **-$52.02** ("Momentum faded Close < VWAP")
  - Peak was +$42 (11:35am area); gave back everything â†’ 5th round-trip of the day
  - Note: trade record entry_at=14:46 = post-restart adoption time, original fill was 14:01 @ 312.65
- NEW TRADE: SELL 27 MU @ 896.51 (**gap_and_go**) at 15:22 â€” orb pause expired ~15:01, MU cooldown expired ~14:52
  - Third MU short of the day; this one fading a rebound (MU hit 905 then stalled)


### UPDATE 3 â€” 15:28 UTC: MU #2 STOPPED; BOOK FLAT
- MU gap_and_go short (896.51) stopped @ 899.37 â†’ **-$77.22** (6-min hold)
- Stop was only $1.27 away when price tagged it â€” same noise-tight-stop pattern
- **BOOK FLAT since 15:28.** Engine idle, cooldowns active, no new entries


### Post-exit validation (as of 15:30 UTC) â€” exits were all CORRECT
| Symbol | Exited | Now | Since-exit hi | Verdict |
|---|---|---|---|---|
| AMD | 456.45 stop | 455.9 | 458.53 | stop right â€” never traded back near entry |
| MU | 897.95 stop | 901â†’905 | 905.16 | stop SAVED ~$83 |
| TSLA | 354.11 rsi | 357.74 | 358.67 | best exit â€” avoided ~$250 |
| NVDA | 209.76 stop | 209.4 | 210.34 | wash |

**Conclusion: losses came from entries (late chases), NOT premature exits.**


### FINAL LEDGER (as of 15:30 UTC / 11:00 ET) â€” 6 trades, 6 losses
| # | Trade | Entryâ†’Exit | P&L |
|---|---|---|---|
| 1 | AMD orb short | 452.85â†’456.45 | -194.40 |
| 2 | MU orb short | 890.25â†’897.95 | -208.03 |
| 3 | TSLA rsi2 short | 353.91â†’354.11 | -13.80 |
| 4 | NVDA orb short | 208.96â†’209.76 | -93.20 |
| 5 | AAPL orb long | 312.65â†’~311.98 | -52.02 |
| 6 | MU gap_and_go short | 896.51â†’899.37 | -77.22 |

**REALIZED: -$638.67 Â· Equity: $97,486 (-2.51% from $100k paper start)**


### Session-level conclusions
1. 5/6 trades were shorts in one tech-flush regime; the lone long also died on the same chop.
2. Every entry chased an extended move (VWAP distances: +1.2 long / -0.35..-14.9 shorts).
3. Stops from intraday ATR = 0.35â€“0.9% of price vs 3â€“5% daily ranges â†’ noise killed 4/6.
4. Round-trips everywhere: peak unrealized across losers â‰ˆ +$240 banked nothing (no sub-2R partials).
5. Exits themselves were validated good â€” symbols kept moving against original positions after exit.
6. Risk plumbing flawless: slippage â‰¤$0.24/fill, governor paused orb after 3 losses, cooldowns armed, daily cap respected (realized 0.64% < new 3% cap).


### UPDATE 5 â€” 16:45 UTC: SCANNER/SCREENER PIPELINE OVERHAUL (deployed)
Problems found & fixed:
1. **Alpaca screener endpoint dead all day** (free plan â†’ 404) â†’ zero live movers ever injected.
   FIX: `_snapshot_fallback_movers()` in scanner.py â€” one batched snapshot call over a new
   ~148-name liquid universe; ranks real-time %chg vs prev close, injects top-10 gainers + losers.
   Same cache/TTL as screener path; screener stays primary when available.
2. **BOT_EXTRA_POOL was dead code** â€” CANDIDATE_POOL computed BEFORE the flag extended SYMBOL_POOL.
   FIX: reordered so flag applies (pool 41 â†’ 50). start.ps1 now exports BOT_EXTRA_POOL=1.
3. **Size filters strangled discovered movers**: Stage1 min_price=$5 + $390M/day liquidity floor,
   plus RiskManager entry gates on the same. FIX: candidates tagged source=live/static;
   live movers bypass both scanner floors and risk floors (penny stocks eligible by policy).
4. **UI**: quotes payload now carries `mover` field; Watchlist shows â–²G / â–¼L / â‡ªGAP badges.

Verification (16:45 UTC):
- pool=50 Â· [MoverFallback] 110 candidates â†’ 10 gainers (MSTR SNAP MELI TGT CMG) + 10 losers (LUNR RGTI ASTS QBTS IONQ)
- [Stage1] Evaluating 65 symbols (50 static + 15 live) â†’ 21 passed
- Watchlist gained NEW scanner symbols: LCID, LUNR, RKLB
- Live movers size-filters exempt: 15 symbols synced to risk manager
- Quotes show mover tags (LCID/LUNR/RKLB/MU=gap, AMZN=gainer, NVDA=loser)
- ml_confidence_threshold lowered 0.62 â†’ 0.52 (live)
- Tests: 100/100 pass
- No new trades; all symbol cooldowns active (MU until ~15:58)

### UPDATE 6 - 17:19 UTC: MASTER-REPO SCANNER COMPARISON + CORRECTIONS
Compared Alpha-Bot Master's scanner stack (DiscoveryCoordinator, top_movers_scanner,
gap_scanner, MarketRiskAggregator) against Betadesk.

Ported corrections:
1. Open-position protection: _refresh_watchlist now unions broker positions into the watchlist.
   Before, data.poll(watchlist) meant a symbol dropped by Stage2 lost ALL strategy-managed
   exits while holding a position (only server-side stop remained). Master protects these.
2. Quote freshness guard in snapshot fallback (skip stale snapshots >5 min), like Master.

Verified live: pool=50, MoverFallback active (106 candidates -> 10+10), watchlist rotating
in LCID/LUNR/RGTI, engine clean.

NOT ported (optional future work):
- DiscoveryCoordinator full-universe scan via free Alpaca assets API (batched, budgeted,
  daily-deterministic shuffle; shortlist top-50 by dollar-vol x |chg|) -- supersedes static universe
- MarketRiskAggregator multi-signal regime gate (fail-closed UNKNOWN)
- Scanner-level ML-AUC tier validation + per-symbol filter diagnostics
- Watchlist TTL retention (scanned symbols linger 3 scans instead of instant drop)

### UPDATE 7 - 17:40 UTC: BATCHED ALPACA DATA (1 request instead of N)
Root cause of recurring "too many requests": data.poll() fired ONE request PER SYMBOL every
tick (~14 x each 5s ~= 170 req/min alone), plus per-symbol warmups.

Fix:
- alpaca_data.get_bars_multi(): native alpaca-py multi-symbol StockBarsRequest (1 HTTP call)
- DataProvider.get_bars_multi default: loops get_bars (synthetic/yahoo unaffected)
- DataManager.poll(): one batched fetch per tick (150-min window, trimmed to 120 bars/symbol)
- DataManager.warmup(): one batched fetch (4-day window, trimmed to 800 bars/symbol)

Verified: engine boot clean, 0 errors, tick advancing, 14/14 quotes streaming.
Poll load: ~170 req/min -> ~10 req/min. Remaining per-symbol calls: Stage1 daily bars
(cache-served after first pass each day).

### UPDATE 8 - 19:25 UTC: SCANNER-TO-TRADE PIPELINE PROVEN END-TO-END + FINAL LEDGER
Trade #7: SELL 1451 LUNR @ 16.78 (bb_squeeze) at 17:56 -- the FIRST trade from the new
scanner-discovered universe (LUNR was injected by [MoverFallback] as a top loser).
Exited 18:05 @ 16.83 -> -72.55. 1-minute cooldown armed per user config ("cooling down
this ticker for 1 minutes" -- the new setting visible working in production logs).

Post-overhaul health window (17:19-19:25 UTC):
- Scanner cycles clean every ~15 min; watchlist rotating LCID/LUNR/RGTI/HPQ in and out
- Live-mover exemption list syncing each scan (12-15 syms)
- ZERO rate-limit errors since batched-poll deploy
- No halts; consec_losses=1 (LUNR); book flat into EOD window (flatten 15:55 ET)

FINAL DAY LEDGER: 7 trades, 0 wins, realized -711.22 | equity 97,413.92 (-2.59%)
AMD -194.40 / MU#1 -208.03 / TSLA -13.80 / NVDA -93.20 / AAPL -52.02 / MU#2 -77.22 / LUNR -72.55
Note: LUNR loss is small relative to prior chases and the setup source is now measurable --
watch whether bb_squeeze on discovered losers performs over coming days before judging.
