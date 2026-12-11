# Strategy Research — DB evidence vs literature vs implementation

Date: 2026-12-11. Branch: `fix/log-driven-loss-controls`.

Each of the 10 enabled strategies was compared three ways: (1) Sai's own
paper-trading DB (2,540 closes, Jul 7–Dec 10 2026, net −$17,790; see the
forensic report), (2) external evidence — peer-reviewed papers, SSRN/arXiv
quant research, and cost-aware practitioner replications, preferring
out-of-sample results — and (3) the current code, line by line.

Design rules applied to every change: **no halts, no bans, no hard vetoes** —
weak contexts trade smaller via `dynamic_size_multiplier` with floors; all 10
strategies keep participating; EOD flatten; paper mode. New/changed
parameters are registered in `participation.TUNABLE_PARAMS` (every key
verified to exist in the strategy's `default_params`) so the self-improve
shadow loop can validate them instead of trusting literature blindly.

**No profit guarantee.** Several literature effects are daily/monthly-horizon
or commission-only-cost results; they are used here for sign, asymmetry, and
sizing structure. Magnitudes must be earned in shadow/paper evidence.

Cross-cutting findings:

- The bot's `vol_z` (20-bar rolling z-score of 1-minute volume, including the
  current bar, not time-of-day normalized) is **not** the relative-volume
  selection variable the literature supports. True opening relative volume
  (first-5-min volume vs 14-day same-window mean) is the single highest-value
  future data addition; it needs scanner/context plumbing and is listed as
  residual work, not faked here.
- Short legs are structurally harder (momentum-crash asymmetry, end-of-day
  loser bid, high-volume visibility premium, borrow/squeeze). Every strategy
  now sizes shorts below longs by default, rising only with stacked alignment.
- Fixed far R targets suppress the scale-out/runner mechanism Sai's DB shows
  working. Scale-outs moved to 1.0–1.5R where the thesis is mean-reversion or
  compression-release; runners keep peak-harvesting.
- Hard vetoes that remained inside strategies (regime, SPY concordance,
  stretch, volume cliffs) were converted to derisk multipliers.
- Several tunables were dead (registered but not in `default_params`, or
  overridden by preset values). Registry and preset were reconciled.

---

## orb — DB: −$15,063 (longs −$15,332 PF 0.58; shorts +$269 PF 1.01)

Literature: Zarattini, Barbon & Aziz, *A Profitable Day Trading Strategy For
The U.S. Equity Market* (SSRN 4729284) — unfiltered 5-min ORB ≈ worthless;
selecting top-20 by opening relative volume is the result; 5-min range beats
15/30/60; direction locked to first candle; stop 0.1×daily ATR; no target,
flat at close; **commission-only costs**, and cost-aware replications find
the edge much smaller or gone net of spread/slippage
(https://kruegeralgorithms.com/en/research/opening-range-breakout-paper-replication).
Gao, Han, Li & Zhou (2018, JFE) support opening-direction information, not
midday continuation entries.

Gaps found: 15-min range on unselected names, both directions, market entry
at breakout-bar close, wide forced-cushion stop, constant 0.8 confidence,
dead short volume floor, chop scale-out wrongly applied in VOLATILE,
position management skipped when event/facts missing, acceptance read from
premarket-contaminated frame, case-sensitive state keys.

Changes: position management always runs; direction-specific volume floors;
chop 0.75R RANGE-only; RTH-scoped acceptance; case-normalized keys; graded
confidence (volume/acceptance/RS); long base size 0.55× rising to 1.0 only
with acceptance + institutional volume — asymmetry by sizing, not ban.

Not adopted: 5-minute direction-locked range and 0.1×daily-ATR stop as live
defaults — DB 09:30 bucket was toxic for unselected both-direction entries,
and the paper's costs are understated. Both are shadow-challenger material
once true opening relative volume exists. Residual: without RV selection,
ORB remains the weakest-evidenced strategy; expectancy priors keep it small.

## gap_and_go — DB: +$303 (gap longs +$1,274 recent)

Literature: PEAD (Ball & Brown; Bernard & Thomas) conditions on earnings
surprise, decays in large caps, and is a weeks-long effect; Lou, Polk &
Skouras (2019, JFE) show overnight winners fade intraday at monthly horizons —
cautionary for gap-up longs without catalyst/abnormal volume. Continuation
is discriminated by catalyst, abnormal relative volume, gap size in
daily-ATR units (inverted-U), and early acceptance.

Gaps found: "gap" was scanner intraday % change, not overnight gap; preset
window 13:30 contradicted morning-drive design; SPY concordance hard veto;
stop could land wrong-side of entry; no large-gap exhaustion handling;
`atr_stop_mult` tunable didn't exist.

Changes: true overnight gap primary (intraday % only a drift feature);
wrong-side stop guard with derisk; SPY veto → derisk; time-decay sizing
10:45→12:30 to floor; real `stop_atr_mult`; inverted-U gap-size derisk.

Not adopted: catalyst tagging (no headline/SUE feed wired) and ATR-normalized
gap scoring (needs daily ATR on context) — residual work.

## momentum — DB: +$822; momentum-fade exit family ≈ −$17k bot-wide

Literature: intraday momentum is first-half-hour → last-half-hour at market
level (Gao et al. 2018); sub-hour single-stock returns mostly reverse
(Heston, Korajczyk & Sadka 2010); end-of-day single-name reversal fights late
entries (Baltussen, Da & Soebhag); volatility-scaled sizing nearly doubles
momentum Sharpe (Barroso & Santa-Clara 2015). A 1-minute EMA cross is the
weakest-evidence form of "momentum."

Gaps found: labelled 2.5R target was really ~1.25R on wide bars (stop and
target used different ATRs); fade exit was disposition-asymmetric (held
underwater-above-VWAP, cut winners in same state); SPY/structural/stretch
hard vetoes; shorts allowed at RSI 20 climax; entry delay silently coupled
to incubation parameter.

Changes: consistent effective-risk geometry; symmetric VWAP-state
invalidation exit; vetoes → floored derisks; short RSI floor 30 with size
ramp; explicit entry-delay default (preset pins 10m).

Not adopted: full state-entry redesign (pullback-to-EMA9/VWAP reclaim) and
last-half-hour variant — shadow-test candidates; trigger change needs
evidence, not assertion.

## bear_momentum — DB: +$25 (short-only, most guarded)

Literature: momentum crashes are short-leg, panic-state phenomena (Daniel &
Moskowitz 2016); high-volume losers rebound/squeeze (Lee & Swaminathan 2000;
Gervais, Kaniel & Mingelgrin 2001 visibility premium).

Gaps found: signal carried no scale-out target/trail; breakeven full-exit
truncated runners before scale-out; preset allowed full-size entries to
15:55 into end-of-day reversal; capitulation exception traded full size;
SPY-bull hard veto.

Changes: scale-out target + trail on signal; +1.5R banks half, runner stop
to breakeven; afternoon derisk ramp 14:30→15:30 to floor; capitulation =
derisked probe; SPY-bull → derisk unless idiosyncratic weakness confirmed.

## news_breakout — DB: +$1,819 PF 1.28; shorts −$782 recent

Literature: drift after bad public news > good news; extreme moves without
news reverse (Chan 2003); abnormal volume strengthens drift mainly for
positive news (Choi & Kim; Garfinkel & Sokobin); PEAD horizon is weeks, so
EOD-flat trading is gap continuation, not PEAD. The strategy contains no
news — it is a gap+volume shock proxy.

Gaps found: NaN ATR/VWAP/gap could produce NaN stops or pass location checks;
recent-high breakout test included current bar (near-tautological);
PMH/PML boost fired for stale/far clears; `reset()` left pending state;
`min_gap_pct`/`min_vol_z` tunables could never bind under the SHOCK gate;
symmetric long/short geometry despite DB asymmetry.

Changes: NaN fail-safe derisks, no NaN geometry; prior-bar extremes;
recent+proximate PMH/PML boost only; full reset; shorts 0.60× base with
earlier 1.5R scale-out; params aligned to SHOCK reality (3%/3.0) and
documented. Preset start moved 09:30→09:45 (toxic open bucket).

Not adopted: two-stage catalyst registry (record shock at open, enter on
retest without same-bar volume spike) and headline/SUE tagging — needs
events/news plumbing; listed residual.

## vwap_reversion — DB: +$666 (longs +$1,358 PF 2.13; shorts −$691)

Literature: VWAP-band fade is practitioner convention with weak direct
alpha evidence; naive ±2σ fades lose after costs in index tests. Short-term
reversal is liquidity-provision compensation (Nagel 2012), largest in
illiquid names but often below transaction costs (Avramov, Chordia & Goyal
2006); large-cap, low-turnover construction works better (De Groot, Huij &
Zhou 2012). Sai's long-side DB result is the primary evidence; filters do
the work.

Gaps found: hard RANGE-only veto (regime weights dead); max-stretch check
measured breakout-direction extension so never fired for fades; VWAP slope
crossed session segments; scale-out at VWAP blocked unless ≥0.8R/1ATR —
completed thesis round-tripped; flat 0.80 confidence distorted conflict
resolution; volume-climax cutoff too permissive.

Changes: regime derisk (RANGE 1.0, trend 0.40, volatile 0.35); fade-side
stretch derisk beyond 3 ATR; RTH-scoped slope; ungated scale-out at VWAP;
graded confidence incl. VWAP-σ z-distance; short base 0.60×; context
vetoes → derisks.

## rsi2_reversion — DB: −$3,595

Literature: canonical Connors RSI(2) is daily, 200-day-SMA trend-filtered,
fast normalization exit (close > 5-day SMA / RSI recovery), originally no
stop. Modern replications: decayed, cost-sensitive, sometimes negative net
of 10bp/side. A 1-minute RSI(2) rule is a different strategy.

Gaps found: geometry was the defect — stop ≥2×effective ATR or 0.60%,
target 2.5R (≈5 ATR), normalization exit refused until +2.0R (preset), so
winners round-tripped; no daily trend filter; bought above VWAP (trend
pullback wearing mean-reversion geometry); 10:00 structural-trend inversion
bug; shorts banned; dead `vol_z_min` tunable.

Changes: profit gate 0.5R, exit RSI 70, scale-out on, stop 1.25 ATR /
0.35% floor with climax-bar cap, target 1.5R, inversion fixed, EMA50/daily-
SMA20 context derisks, short probes enabled at 0.40× in genuinely weak
context. Preset synced to new defaults (it previously overrode all of them).

Not adopted: daily SMA200/RSI(2) context and 5m/15m variants — need daily
context plumbing; SMA20 proxy derisk until then. Residual: still the
least-proven family; expectancy floor keeps it probe-sized.

## bb_squeeze — DB: −$732 (longs +$1,094; shorts −$1,826)

Literature: TTM squeeze (BB inside Keltner, momentum histogram) is a
volatility state, not an edge; independent cost-aware tests are negative to
breakeven. Direction, acceptance, exit, and costs decide. Selection by
abnormal volume matters more than trigger shape (Zarattini et al.).

Gaps found: "confirmation" allowed entry after retracing back inside the
band (false-breakout population); 3.5% min-profit floor ≈9–17R on 1-min ATR
so scale-out rarely triggered; no Keltner/duration/momentum component;
VOLATILE hard veto; long-first evaluation burned valid shorts; short
asymmetry too weak; no late-day taper.

Changes: acceptance scoring (hold beyond band 1.0×, retraced 0.4×); min-
profit floor 0, scale-out 1.5R (shorts 1.0R); short base 0.45× rising with
stacked alignment; both sides evaluated, better candidate wins; VOLATILE
and context vetoes → derisks; peak-based runner recognition; late taper.

Not adopted: true Keltner squeeze as live default — shadow arm B candidate;
current width-percentile rule kept as control so the comparison is measurable.

## trend_pullback — DB: −$889

Literature: trend evidence is higher-horizon (Moskowitz, Ooi & Pedersen
2012, 1–12 months); ADX hard gates repeatedly hurt in controlled filter
tests; Raschke Holy Grail modified tests are negative. ADX/ER belong as
continuous sizing features with directional components.

Gaps found: "trend" was 20–50 minutes (no HTF alignment); EMA9
falling-knife gate was dead code (mutually exclusive conditions); volume
cap applied to trigger bar, capping resumption expansion; stop >1.75 ATR
hard-rejected; 2.5R target delayed scale-out; trail = full R.

Changes: EMA9 slope feature derisk; volume climax derisk; wide stop →
inverse derisk; scale-out 1.5R, tighter trail; pullback quality scoring
(depth/duration/volume contraction); trigger quality in confidence; HTF
proxy alignment multiplier (EMA50 slope + SPY VWAP side + daily SMA20).

Not adopted: true 15m/60m EMA alignment (needs multi-timeframe context);
proxy used until then.

## relative_strength — DB: −$839 (longs −$1,283; shorts +$444)

Literature: cross-sectional momentum is intermediate-horizon and skips the
most recent period because short-horizon returns reverse (Jegadeesh &
Titman 1993; Heston et al. 2010); overnight-formed momentum reverses
intraday (Lou, Polk & Skouras 2019); residual momentum roughly doubles
risk-adjusted profit vs total-return ranking (Blitz, Huij & Martens 2011);
much stock momentum is industry momentum (Moskowitz & Grinblatt 1999);
vol-scaling and crash-state derisking help (Barroso & Santa-Clara; Daniel &
Moskowitz).

Diagnosis: the long leg bought top-of-pool, gap-driven names already faded
below VWAP — systematically buying intraday reversal of overnight momentum,
with a permanent pipeline VWAP-misalignment handicap. Short leg
(distribution breakdown) is structurally sounder, matching DB.

Gaps found: event gate made VWAP-reclaim longs impossible; EXPANSION
precedence starved RS of its best bars; `atr_stop_mult` tunable dead;
pool rank biased/unstable, gap-contaminated, beta-loaded; vol cliff;
flat 0.8 confidence; no thesis exit; backtests can't supply `rs_score`.

Changes: reclaim band in event gate; extreme-RS preempts EXPANSION;
stop/RR params wired with direction split; graded confidence, long base
below short; volume derisk curve; symmetric VWAP caps; pipeline no longer
double-penalizes RS defining feature; RS-decay scale-out after min hold.

Not adopted: residualized/vol-normalized formation, intraday-only formation
with skip, per-bar rank refresh — need scanner/context work; highest-value
residual item for this strategy. Watch short participation: far-above-VWAP
shorts no longer classify under the mirror band.

---

## Residual risks / next evidence

- True opening relative volume + daily ATR on context (ORB/gap selection).
- Catalyst identity (earnings/headline) for news/gap; daily SMA200/RSI for
  RSI2; multi-timeframe alignment for trend_pullback; residual RS formation.
- `rs_score` in backtests so RS can be replay-validated.
- Self-improve simulator can only filter/derisk stored trades; loosened
  thresholds need shadow-book/paper A/B, not just parameter tuning.
- Paper-test 3–4 weeks; judge per strategy×direction expectancy after costs,
  capture ratio vs 0.42 baseline, fade-exit family total, participation.
  Promote/derisk on evidence; nothing here guarantees profit.

## Sources (selected)

- Zarattini, Barbon & Aziz (2024), SSRN 4729284 — stocks-in-play ORB.
- Gao, Han, Li & Zhou (2018), JFE — intraday momentum.
- Heston, Korajczyk & Sadka (2010), JF — intraday return patterns.
- Lou, Polk & Skouras (2019), JFE — overnight/intraday tug of war.
- Jegadeesh & Titman (1993); Moskowitz & Grinblatt (1999); Blitz, Huij &
  Martens (2011); Daniel & Moskowitz (2016); Barroso & Santa-Clara (2015).
- Chan (2003), JFE — news vs no-news drift. Bernard & Thomas (1989) — PEAD.
- Lehmann (1990); Jegadeesh (1990); Avramov, Chordia & Goyal (2006);
  De Groot, Huij & Zhou (2012); Nagel (2012) — short-term reversal.
- Moskowitz, Ooi & Pedersen (2012) — time-series momentum.
- Connors RSI(2) canonical form via StockCharts ChartSchool; modern
  replication summaries cited in review notes.
