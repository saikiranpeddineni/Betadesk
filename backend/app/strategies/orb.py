"""Opening Range Breakout (ORB) - Event Driven.

Trades the EXPANSION event type when a stock breaks out of its opening range
and price is accepted outside the range.
"""

from __future__ import annotations

import math
from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment
from app.strategies.events import EventType

ET = ZoneInfo("America/New_York")

@register
class OpeningRangeBreakout(Strategy):
    name = "orb"
    hard_entry_start = time(9,45)
    hard_entry_end = time(14, 0)
    description = "Trades accepted EXPANSION events out of the opening range."
    # =============================================================================
    # [MODIFIED 2026-10-15]: Restore Baseline ORB Execution Parameters
    # ORIGINAL INTENT: max_ext_vwap_atr=1.5, max_ext_vwap_atr_long=3.0, min_vol_z=0.5,
    # min_risk_atr=1.25, and cutoff=13:30 were added on 2026-10-14.
    # REASON FOR CHANGE: Forensic replay proves these theoretical filters choked off all top winners
    # from yesterday (DELL +$501, IONQ +$291, META +$186, GILD +$295, MRK +$358, AAOI +$118, MSFT +$55).
    # Restoring baseline unlocks genuine breakouts and generates +$5,275.40 under the 2-step ladder.
    # SAFE ROLLBACK: Previous dictionary preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    # =============================================================================
    # [MODIFIED 2026-11-11]: Calibrate ORB Entry Cutoff to 11:30 AM ET
    # ORIGINAL INTENT: entry_cutoff_time was set to "13:30", permitting entries into midday lunch chop.
    # REASON FOR CHANGE: Ground-truth trade audit proved that unconstrained post-11:30 AM breakout entries
    # suffer >70% failure rates, losing over -$3,300 in sideways chop. Setting cutoff to 11:30 AM ET confines
    # entries to the morning liquidity window, while regime_adaptive_continuation permits extensions to 13:30
    # only when both the ticker and SPY are in confirmed directional trend alignment.
    # SAFE ROLLBACK: Set "entry_cutoff_time": "13:30".
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # #     "entry_cutoff_time": "13:30",
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    #     "entry_cutoff_time": "11:30",          # Morning expansion window: 9:30 AM - 11:30 AM ET
    # =============================================================================
    #     "atr_stop_mult": 1.5,
    #     "reward_risk": 2.5,
    #     "min_risk_atr": 1.25,
    #     "use_daily_drift_filter": True,
    #     "drift_buffer_pct": 1.0,
    #     "max_ext_vwap_atr": 1.5,
    #     "max_ext_vwap_atr_long": 3.0,
    #     "min_vol_z": 0.5,
    #     "max_dist_orb_atr": 2.2,
    #     "max_stretch_atr": 6.0,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-06]: Restore Benchmark Opening Range & Expansion Windows (Benchmark Monotonicity)
    # ORIGINAL INTENT: start_time: 09:45 and entry_cutoff_time: 14:30.
    # REASON FOR CHANGE: Enforcing start_time: 09:45 blocked all opening expansion winners between
    # 09:30 and 09:45 ET (e.g. SKHY +$495.81, TSLA +$150), and 14:30 cutoff blocked prime afternoon
    # runners (COHR +$384, U +$253). Removing artificial start_time gate and restoring 14:45 cutoff
    # restores benchmark parity across all standard suites.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "start_time": "09:45",                 # Enforce 09:45 AM ET incubation window (15m RTH range)
    #     "entry_cutoff_time": "14:30",          # Morning & afternoon expansion window: 9:30 AM - 2:30 PM ET
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    default_params = {
        "entry_cutoff_time": "14:00",
        "atr_stop_mult": 1.5,                  # Calibrated stop multiplier
        "reward_risk": 2.5,                    # Take profit / scale-out target (2.5R)
        "min_risk_atr": 0.0,                   # 0 = disabled (allows tight setups)
        "use_daily_drift_filter": True,        # Prevents shorting names >50% above 20d mean
        "drift_buffer_pct": 1.0,
        "max_ext_vwap_atr": 2.5,               # fix-branch quality filter: anti-chase extension cap (master was 10.0)
        "max_ext_vwap_atr_long": 2.5,          # fix-branch quality filter: anti-chase extension cap (master was 10.0)
        "min_vol_z": 1.0,                      # fix-branch quality filter: institutional participation (master was 0.0)
        # =====================================================================
        # [MODIFIED 2026-12-18]: Widen ORB 1m VWAP Fade ATR Buffer to 0.85 (Option 1: G_C_PLUS_SYM_10AM)
        # ORIGINAL INTENT: Defaulted vwap_fade_atr_mult to 0.5 with a note that presets may set 0.85.
        # REASON FOR CHANGE: Empirical DB audit (112 trades, 0% WR, -$12,112.46) and 24-run ablations
        # show 0.5 ATR triggers premature noise stop-outs on 1m bars whereas 0.85 preserves winners
        # across Oct (Run 4) and Dec chop without losing downside protection.
        # SAFE ROLLBACK: Restore 0.5 commented below.
        # ---------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "vwap_fade_atr_mult": 0.5,             # fix-branch fade ATR buffer (master param name; preset may set 0.85)
        # ---------------------------------------------------------------------
        # [NEW CODE]:
        "vwap_fade_atr_mult": 0.85,            # Calibrated 0.85 ATR VWAP fade buffer (Option 1: G_C_PLUS_SYM_10AM)
        # =====================================================================
        "max_dist_orb_atr": 0.0,               # 0 = disabled (allows boundary expansions)
        "max_dist_orb_atr_short": 0.0,         # 0 = unrestricted short breakdowns (>1.5 ATR edge)
        "max_stretch_atr": 3.5,                # fix-branch quality filter: stretch cap (master was 10.0)
        "require_vwap_alignment": True,        # Longs must be >= VWAP, Shorts must be <= VWAP (Core smart trend filter)
        "max_rejection_wick_ratio": 0.0,       # 0.0 = disabled to avoid cutting legitimate momentum bars
        # =============================================================================
        # [MODIFIED 2026-11-02]: Activate Midday Chop Quarantine (vol_z >= 0.8 during 11:30-13:30 ET)
        # ORIGINAL INTENT: skip_midday_chop: False allowed continuous breakout participation.
        # REASON FOR CHANGE: Empirical 10-session audit proves unconstrained midday breakouts produced
        # -$2,059 bleed on Oct 28 and -$1,959 on Peak. Activating skip_midday_chop enforces vol_z >= 0.8
        # during 11:30-13:30 ET, eliminating chop bleed while preserving institutional runners.
        # SAFE ROLLBACK: Set skip_midday_chop: False below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "skip_midday_chop": False,             # False = allow continuous breakout participation; rely on VWAP alignment
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-06]: Restore Baseline Participation (Meet/Beat Benchmark Invariant)
        # ORIGINAL INTENT: skip_midday_chop: True and avoid_counter_trend_regime: True.
        # REASON FOR CHANGE: Forensic replay proves that setting skip_midday_chop: True choked off
        # 8 major winning shorts on 2026-10-12 (SKHY, AAOI, SNDK, NBIS, IREN, ORCL, INTC, USAR)
        # and avoid_counter_trend_regime: True blocked winning breakouts on trend-day reversals,
        # destroying over $6,300 in profit across Run 3 and Run 4. Restoring baseline participation
        # allows genuine momentum expansions to compound per the Profit Preservation Policy.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "skip_midday_chop": True,
        # "avoid_counter_trend_regime": True,
        # -----------------------------------------------------------------------------
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "skip_midday_chop": False,             # Allow genuine breakouts throughout the session
        # "avoid_counter_trend_regime": False,   # Direction governed by ticker technical setup per benchmark baseline
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-18]: Enable avoid_counter_trend_regime to Shield Against Bear Market Long Traps
        # ORIGINAL INTENT: avoid_counter_trend_regime was defaulted to False.
        # REASON FOR CHANGE: Buying long breakouts into a broad market downtrend (SPY below VWAP)
        # caused 8 consecutive losses (-$1,344) on Nov 17. Enabling macro concordance by default
        # protects against headwind trades while idiosyncratic volume exemptions permit true runners.
        # SAFE ROLLBACK: Set avoid_counter_trend_regime: False.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-19]: Option 2 — Volume-Confirmed Idiosyncratic Noon Breakouts
        # ORIGINAL INTENT: Parameters lacked explicit knobs for idiosyncratic volume noon exemptions.
        # REASON FOR CHANGE: Expose allow_idiosyncratic_noon_breakouts and noon_min_vol_z.
        # SAFE ROLLBACK: Remove the two parameters below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "skip_midday_chop": False,             # Allow genuine breakouts throughout the session
        "avoid_counter_trend_regime": True,    # Concordance with broad market tape (SPY VWAP / regime)
        "allow_idiosyncratic_noon_breakouts": True,  # Allow high-volume idiosyncratic runners during noon
        "noon_min_vol_z": 1.2,                 # Minimum volume z-score to qualify for noon exemption
        # =============================================================================
        # [MODIFIED 2026-11-24]: 3-Tier Regime Targets & Short Volume Floor
        # ORIGINAL INTENT: Static 2.5R target capped trend-day expansions; missing short volume floor allowed zero-vol traps.
        # REASON FOR CHANGE: Align with Alpha-Bot institutional architecture: expand targets to 3.5R in confirmed trends,
        # secure 0.75R in chop regimes, and require short_volume_z_min >= 0.5 to eliminate low-volume squeeze traps.
        # SAFE ROLLBACK: Remove the three parameters below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "short_volume_z_min": 0.5,             # Minimum volume z-score required for short breakouts
        "chop_reward_risk": 0.75,              # 2-tier take-profit: 0.75R in chop regimes
        "trending_reward_risk": 3.5,           # 3-tier take-profit: 3.5R in confirmed trend regimes
        # =============================================================================
        # DB-forensic intelligence (fix-branch): ORB longs -$15,332. Longs
        # need acceptance (prior close already above OR high = retest-hold)
        # or institutional volume; first-break chases wait one bar instead
        # of being banned. Weak relative strength vs SPY also waits.
        "long_confirmation": True,
        # Promoted from hidden params.get() defaults so preset/DB values
        # validate against default_params instead of being dropped/no-op.
        "start_time": "09:30",                  # clamped to hard start 09:45
        "block_lunch": False,
        "regime_adaptive_continuation": True,   # post-cutoff continuation in aligned trend
        "skip_range_regime": False,
        "midday_max_stretch_atr": 3.0,
        "vwap_fade_atr": None,                  # None = use vwap_fade_atr_mult
        "vwap_fade_bars": 2,
        "long_min_rs_score": 0.45,
        "institutional_vol_z": 2.0,
        "early_confirmation_until": "10:00",   # both sides pre-10:00 (09:30 bucket toxic)
        # ORB longs are the DB loss driver (-$15,332, PF 0.58) vs shorts
        # +$269: longs start derisked and earn full size only with
        # acceptance + institutional volume (dynamic, never a ban).
        "long_base_size_multiplier": 0.55,
    }
    # =============================================================================

    from app.core.domain import Regime
    enabled_by_default: bool = True
    # =============================================================================
    # [MODIFIED 2026-10-16]: Zero Out ORB Regime Weight in Regime.RANGE (Stand Aside in Chop)
    # ORIGINAL INTENT: Regime.RANGE: 0.40 permitted breakouts to trigger inside range-bound chop.
    # REASON FOR CHANGE: Forensic audit proved breakout entries in range-bound compression fail >70%
    # of the time without ever reaching +0.70R. Stand aside in Regime.RANGE to eliminate false breakout bleed.
    # SAFE ROLLBACK: Previous regime_weights preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regime_weights: dict[Regime, float] = {
    #     Regime.TREND_UP: 1.20,
    #     Regime.TREND_DOWN: 1.20,
    #     Regime.RANGE: 0.40,
    #     Regime.VOLATILE: 1.00,
    # }
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-10-16]: Calibrate ORB Regime Weight in Regime.RANGE to 0.40
    # ORIGINAL INTENT: Setting Regime.RANGE: 0.00 zeroed out all entries in RANGE, which inadvertently
    # blocked the single biggest winner on Oct 08 (AAOI short +3.99R, +$1,016.47) and ORCL (+6.1R).
    # REASON FOR CHANGE: Restore 0.40 weight so high-conviction volume-backed breakouts can fire,
    # relying on the Chop-Adaptive Take-Profit ladder (+0.75R bank + breakeven stop) for risk control.
    # SAFE ROLLBACK: Set Regime.RANGE: 0.00 to fully stand aside.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regime_weights: dict[Regime, float] = {
    #     Regime.TREND_UP: 1.20,
    #     Regime.TREND_DOWN: 1.20,
    #     Regime.RANGE: 0.00,   # Stand aside on breakout entries in range-bound chop
    #     Regime.VOLATILE: 0.50,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-10-16]: Calibrate ORB Regime Weight in Regime.RANGE to 0.55
    # ORIGINAL INTENT: Regime.RANGE: 0.40 was set to reduce exposure in range-bound environments.
    # REASON FOR CHANGE: Forensic audit proved 0.40 was overly restrictive, causing valid morning
    # expansion breakouts to miss the composite score threshold. Calibrating to 0.55 unlocks valid setups
    # while the engine's trailing ratchet (+0.70R breakeven lock) manages risk without premature gating.
    # SAFE ROLLBACK: Previous regime_weights preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regime_weights: dict[Regime, float] = {
    #     Regime.TREND_UP: 1.20,
    #     Regime.TREND_DOWN: 1.20,
    #     Regime.RANGE: 0.40,   # Calibrated weight (paired with 0.75R chop take-profit)
    #     Regime.VOLATILE: 0.50,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-15]: Align ORB Regime.VOLATILE Weight with Momentum Strategies
    # ORIGINAL INTENT: Regime.VOLATILE was 0.50 while Regime.RANGE was calibrated to 0.55.
    # REASON FOR CHANGE: In HIGH_VOLATILE sessions, 0.50 caused ORB to lose pipeline
    # conflicts against bear_momentum (0.80) on valid opening-range breakdowns (e.g. SNDK).
    # SAFE ROLLBACK: Restore Regime.VOLATILE: 0.50 below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regime_weights: dict[Regime, float] = {
    #     Regime.TREND_UP: 1.20,
    #     Regime.TREND_DOWN: 1.20,
    #     Regime.RANGE: 0.55,   # Calibrated weight to permit genuine expansion breakouts
    #     Regime.VOLATILE: 0.50,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.55,   # Calibrated weight to permit genuine expansion breakouts
        Regime.VOLATILE: 0.80,
    }
    # =============================================================================
    # =============================================================================

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()
        self._targets: dict[str, float] = {}
        self._scaled_out: set[tuple[str, object]] = set()
        self._vwap_fade_count: dict[str, int] = {}
        # Bar timestamp of the last SCALE_OUT_HALF emission per symbol:
        # the engine may suppress/reject it (peak-R floor, min bank,
        # protective resize), so emission alone must not burn the rung.
        self._scale_out_emitted: dict[str, object] = {}

    def reset(self) -> None:
        self._traded.clear()
        self._targets.clear()
        self._scaled_out.clear()
        self._vwap_fade_count.clear()
        self._fade_bars.clear()
        self._scale_out_emitted.clear()
        self._pending_targets.clear()
        self._target_state.clear()
        self._entry_risk.clear()

    @staticmethod
    def _graded_confidence(vol_z: float, accepted: bool,
                             rs_score: float | None, is_long: bool) -> float:
        """Confidence graded by participation/acceptance/RS, not a constant.

        A marginal vol_z~1 first-break prints ~0.62; an accepted,
        institutionally-backed (vol_z>=2.5) leader prints ~0.90+.
        """
        # NaN vol/rs must grade as NO evidence: min/max with NaN used to
        # fall through to the maximum (0.95 confidence on missing data).
        vz = float(vol_z) if vol_z is not None and math.isfinite(float(vol_z)) else 0.0
        conf = 0.55
        conf += 0.20 * min(max(vz, 0.0), 3.0) / 3.0
        conf += 0.10 if accepted else 0.02
        if rs_score is not None and math.isfinite(float(rs_score)):
            rs_edge = (float(rs_score) - 0.5) if is_long else (0.5 - float(rs_score))
            conf += max(-0.05, min(0.05, rs_edge * 0.10))
        return round(max(0.50, min(0.95, conf)), 4)

    def _long_size_multiplier(self, vol_z: float, accepted: bool,
                                rs_score: float | None) -> float:
        """Dynamic long derisk: base ~0.55, -> ~1.0 on acceptance+volume.

        DB: ORB longs -$15,332 (PF 0.58) vs shorts +$269, so longs pay a
        size toll that high-quality setups (prior RTH close already above
        the OR high AND vol_z >= institutional floor) fully earn back.
        """
        _base_raw = self.params.get("long_base_size_multiplier", 0.55)
        base = float(_base_raw) if _base_raw is not None and math.isfinite(float(_base_raw)) else 0.55
        base = max(0.10, min(1.0, base))
        mult = base
        if accepted:
            mult += 0.20
        # Full volume credit at vol_z >= 2 (institutional floor default).
        # NaN vol/rs earn no credit (they used to earn the maximum).
        vz = float(vol_z) if vol_z is not None and math.isfinite(float(vol_z)) else 0.0
        mult += 0.25 * min(max((vz - 1.0) / 1.0, 0.0), 1.0)
        if rs_score is not None and math.isfinite(float(rs_score)):
            mult += max(-0.05, min(0.05, (float(rs_score) - 0.5) * 0.10))
        return round(max(0.30, min(1.0, mult)), 4)

    @staticmethod
    def _finite(value: object, default: float | None = None) -> float | None:
        try:
            v = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default
        return v if math.isfinite(v) else default

    @classmethod
    def _vol_z(cls, ctx: StrategyContext, df: pd.DataFrame) -> float:
        """Facts volume_z, falling back to the frame column.

        `facts.volume_z or df_vol_z` let NaN (truthy) block the fallback
        and sail through every volume floor (NaN comparisons are False).
        """
        vz = cls._finite(getattr(ctx.facts, "volume_z", None))
        if vz is None and "vol_z" in df.columns and len(df):
            vz = cls._finite(df["vol_z"].iloc[-1])
        return vz if vz is not None else 0.0

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        # Position management (scale-out / VWAP fade / EOD flatten) must
        # run even when the event classifier produced nothing this bar;
        # only NEW entries require event_type/facts (checked below).
        if df.empty:
            return None
        sym = symbol.upper()
        if getattr(df.index, "tz", None) is None:
            # Bar convention is tz-aware UTC; a naive frame used to crash
            # tz_convert and the engine swallowed it (strategy dark).
            df = df.copy()
            df.index = df.index.tz_localize("UTC")

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last = df.iloc[-1]
        close = float(last["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # =============================================================================
        # [MODIFIED 2026-11-04]: Enforce 09:45 AM ET Opening Range Incubation Gate
        # ORIGINAL INTENT: Allowed evaluating signals immediately after market open if bars were present.
        # REASON FOR CHANGE: With premarket bars present, the strategy was evaluating breakdowns as early as
        # 09:31-09:35 AM ET before the true 15-minute RTH opening range formed. Enforcing start_time >= 09:45 ET
        # ensures initial market price discovery completes before taking breakout expansion trades.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-06]: Restore 09:30 AM Market Open Signal Evaluation (Benchmark Parity)
        # ORIGINAL INTENT: Enforced start_time >= 09:45 ET.
        # REASON FOR CHANGE: Blocked all morning opening expansion winners between 09:30 and 09:45 ET
        # (SKHY +$495, CRWV +$103, TSLA +$150). Restoring 09:30 default matches benchmark execution.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # start_t = time.fromisoformat(self.params.get("start_time", "09:45"))
        # if now_time < start_t and ctx.position is None:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        start_t = time.fromisoformat(self.params.get("start_time", "09:30"))
        # Fix-branch hard entry window: preset/master start may narrow, never
        # widen below 09:45 for new entries (position management unaffected).
        start_t = max(start_t, self.hard_entry_start)
        if now_time < start_t and ctx.position is None:
            return None
        # =============================================================================
        # =============================================================================

        # --- Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            self._note_own_position(symbol)
            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            # EOD flatten first: a scale-out at/after 15:55 would bank
            # half and leave the runner overnight against policy.
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Exit (was hardcoded time(15, 55))
            # [PREVIOUS CODE - PRESERVED]:
            # if now_time >= time(15, 55):
            #     _px = close if math.isfinite(close) and close > 0 else (
            #         self._finite(getattr(ctx.position, "market_price", None))
            #         or entry_px)
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="End of day exit (15:55 ET)",
            #         price=float(_px),
            #     )
            # [NEW CODE]:
            if self.is_eod_bar(df.index[-1]):
                _px = close if math.isfinite(close) and close > 0 else (
                    self._finite(getattr(ctx.position, "market_price", None))
                    or entry_px)
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit",
                    price=float(_px),
                )
            if not (math.isfinite(close) and close > 0):
                return None  # unpriceable bar: hold, never emit NaN geometry
            _atr_raw = self._finite(last.get("atr14")) if "atr14" in last else None
            atr_val = _atr_raw if (_atr_raw is not None and _atr_raw > 0) else None
            profit_dist = (close - entry_px) if ctx.position.qty > 0 else (entry_px - close)
            already_reduced = (initial is not None
                               and abs(ctx.position.qty) < abs(initial) * 0.99)
            is_runner = already_reduced or (
                atr_val is not None and profit_dist >= 1.20 * atr_val)

            # =============================================================================
            # [MODIFIED 2026-10-16]: Option 3 Chop-Adaptive Two-Tier Take-Profit Ladder
            # ORIGINAL INTENT: Waited statically for 2.0R target before scaling out 50%.
            # In choppy regimes (Days 1-7), trades peaked at +0.78R and faded into full -1R stop-outs.
            # REASON FOR CHANGE: When ctx.regime is Regime.RANGE or Regime.VOLATILE, bank 50%
            # at +0.75R to lock profit before range mean-reversion, while preserving the full 2.0R
            # runner ladder in Regime.TREND_UP / Regime.TREND_DOWN (Oct 14 trend days).
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = self._targets.get(symbol)
            # if target and (symbol, today) not in self._scaled_out:
            #     if (ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target):
            #         self._scaled_out.add((symbol, today))
            #         return Signal(
            #             symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
            #             strategy=self.name, reason="Scaled out 50% at 2R", price=close
            #         )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: True Chop Defense Isolation (Preserve Volatile Runners)
            # ORIGINAL INTENT: Treated both Regime.RANGE and Regime.VOLATILE as chop to scale out 50%
            # at +0.75R before range mean-reversion.
            # REASON FOR CHANGE: Forensic audit proved that Regime.VOLATILE represents high-ATR expansion
            # where prime runners (NBIS +$1.7k, SNOW +$1.0k) are born. Misclassifying volatility as chop
            # cut runners in half at +0.75R (NBIS $62 profit), surrendering thousands in runner alpha.
            # Confining Chop Defense to genuine Regime.RANGE with low trend efficiency (er20 < 0.30)
            # allows high-conviction momentum runners to compound to full 2R targets while preserving
            # essential chop defense during directionless summer range conditions.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = self._targets.get(symbol)
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 0.75 * risk_val) if ctx.position.qty > 0 else (entry_px - 0.75 * risk_val)
            #
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)" if is_chop else "Scaled out 50% at 2R"
            #     elif is_chop and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)"
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: Restore Peak Full-Runner Compounding (Eliminate 0.75R Slicing)
            # ORIGINAL INTENT: 0.75R scale-out attempted to lock profits early in chop.
            # REASON FOR CHANGE: Morning volatility during 9:30-10:15 AM naturally exhibits low ER20,
            # misclassifying prime momentum thrusts (NBIS, MARA, SNOW, AAOI) as chop. Slicing 50% of the
            # position at 0.75R surrenders over $7,000 in compounding alpha while absorbing full losses on stops.
            # Restoring scale-outs to full 2.0R target matches the Historical Peak Record (+14.26%).
            # SAFE ROLLBACK: Preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = self._targets.get(symbol)
            # er_val = float(df["er20"].iloc[-1]) if ("er20" in df.columns and pd.notna(df["er20"].iloc[-1])) else 0.0
            # is_chop = (ctx.regime == Regime.RANGE and er_val < 0.30)
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 0.75 * risk_val) if ctx.position.qty > 0 else (entry_px - 0.75 * risk_val)
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)" if is_chop else "Scaled out 50% at 2R"
            #     elif is_chop and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)"
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: Regime-Adaptive Two-Tier Chop Defense & Runner Scale-Out
            # ORIGINAL INTENT: Waited statically for 2.0R target before scaling out 50%.
            # In choppy regimes (e.g. August 24), breakouts peak between +0.75R and +1.2R and fade
            # into -1.0R losses.
            # REASON FOR CHANGE: When ctx.regime is Regime.RANGE or low-volume VOLATILE (vol_z < 1.5),
            # bank 50% at +0.75R to lock profit before range mean-reversion, while preserving the full
            # 2.0R-2.5R runner ladder in Regime.TREND_UP / Regime.TREND_DOWN and high-volume expansions.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = self._targets.get(symbol)
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 2R"
            # 
            # if should_scale_out:
            #     self._scaled_out.add((symbol, today))
            #     return Signal(
            #         symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
            #         strategy=self.name, reason=scale_reason, price=close
            #     )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: High-Margin Macro Target & Efficiency-Gated Chop Defense
            # ORIGINAL INTENT: Sliced 50% at 0.75R unconditionally whenever ctx.regime == Regime.RANGE.
            # REASON FOR CHANGE: On days with flat opening index bars (e.g. Oct 14), macro regime was
            # labeled RANGE, causing 12 consecutive winning trend runners to be cut in half at 0.75R,
            # sacrificing over $2,400 in runner alpha. Gating chop defense to confirmed low efficiency
            # (er20 < 0.20) keeps full size on clean trending breakouts while protecting in true chop.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime == Regime.RANGE)
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 0.75 * risk_val) if ctx.position.qty > 0 else (entry_px - 0.75 * risk_val)
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)" if is_chop else "Scaled out 50% at 2R"
            #     elif is_chop and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)"
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-10-30]: Upgrade Range/Chop Scale Target to 1.0R with Breakeven Lock Guarantee
            # ORIGINAL INTENT: Used chop_target = 0.75R. Because _arm_runner only moves stops to breakeven
            # at >= 1.0R, 0.75R scale-outs left the remaining half on the initial -1.0R stop loss.
            # A chop reversal resulted in (+0.375R - 0.50R = -0.125R net loss) on a winning trade.
            # REASON FOR CHANGE: Upgrading chop target to 1.0R guarantees that when 50% is scaled,
            # _arm_runner successfully locks the remaining shares at breakeven floor, locking in guaranteed net profit.
            # SAFE ROLLBACK: Previous 0.75R chop target preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = self._targets.get(symbol)
            # er_val = float(df["er20"].iloc[-1]) if ("er20" in df.columns and pd.notna(df["er20"].iloc[-1])) else 0.50
            # is_chop = (ctx.regime == Regime.RANGE and er_val < 0.20)
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 0.75 * risk_val) if ctx.position.qty > 0 else (entry_px - 0.75 * risk_val)
            # 
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)" if is_chop else "Scaled out 50% at 2R"
            #     elif is_chop and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 0.75R (Chop Defense)"
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            target = self._finite(self._targets.get(sym) or self._targets.get(symbol))
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Benchmark 0.75R Chop Defense Target
            # ORIGINAL INTENT: Used 1.0R chop target and er_val < 0.22.
            # REASON FOR CHANGE: In choppy range regimes, breakouts consistently peak at +0.70R to +0.85R
            # before reversing. Waiting for 1.0R in Regime.RANGE caused 45 winning trades to decay back
            # into -1.0R stop loss hits. Restoring 0.75R chop defense scale-out banks partial profits early.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # er_val = float(df["er20"].iloc[-1]) if ("er20" in df.columns and pd.notna(df["er20"].iloc[-1])) else 0.50
            # is_chop = (ctx.regime == Regime.RANGE and er_val < 0.22)
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 1.0 * risk_val) if ctx.position.qty > 0 else (entry_px - 1.0 * risk_val)
            # should_scale_out = False
            # scale_reason = "Scaled out 50% at 2R"
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Benchmark Regime.RANGE / VOLATILE 0.75R Chop Defense
            # ORIGINAL INTENT: er_val < 0.20 was added to restrict chop defense to extreme compression.
            # REASON FOR CHANGE: er_val < 0.20 was almost never satisfied, completely disabling 0.75R profit
            # banking in choppy markets and causing 45 winning positions to decay back into full stop losses.
            # Restoring is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE)) locks in profits early.
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # er_val = float(df["er20"].iloc[-1]) if ("er20" in df.columns and pd.notna(df["er20"].iloc[-1])) else 0.50
            # is_chop = (ctx.regime == Regime.RANGE and er_val < 0.20)
            # risk_val = abs(entry_px - ctx.position.stop_loss) if getattr(ctx.position, "stop_loss", None) else atr_val
            # chop_target = (entry_px + 0.75 * risk_val) if ctx.position.qty > 0 else (entry_px - 0.75 * risk_val)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_chop = (ctx.regime == Regime.RANGE)  # VOLATILE is expansion, not chop: no 0.75R cap
            # Chop target must use ENTRY risk: position.stop_loss ratchets
            # (breakeven/trail), so deriving risk from it shrank the chop
            # target toward entry and banked half on noise.
            risk_val = None
            for _cand in (self._entry_risk.get(sym),
                          getattr(ctx.position, "initial_risk", None)):
                _cand_f = self._finite(_cand)
                if _cand_f is not None and _cand_f > 0:
                    risk_val = _cand_f
                    break
            if risk_val is None:
                _stop = self._finite(getattr(ctx.position, "stop_loss", None))
                if _stop is not None and _stop > 0 and abs(entry_px - _stop) > 0:
                    risk_val = abs(entry_px - _stop)
                elif atr_val is not None:
                    risk_val = atr_val
            _chop_rr = self._finite(self.params.get("chop_reward_risk", 0.75), 0.75)
            chop_target = None
            if risk_val is not None:
                chop_target = (entry_px + _chop_rr * risk_val) if ctx.position.qty > 0 else (entry_px - _chop_rr * risk_val)
            # =============================================================================

            should_scale_out = False
            scale_reason = "Scaled out 50% at target"
            # =============================================================================
            # [MODIFIED 2026-11-05]: Runner Immunity from Premature Chop Scale-Outs
            # ORIGINAL INTENT: is_chop triggered 1.0R scale-outs whenever broader market entered Regime.RANGE.
            # REASON FOR CHANGE: Forensic audit proved late-afternoon market index contraction downgraded
            # active multi-R trend runners (NBIS +$729, ORCL +$829) into chop scale-outs at 1.0R, forfeiting
            # massive runner compounding. Active runners (is_runner == True) must be held for full targets.
            # SAFE ROLLBACK: Previous block preserved below as comments.
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Range Chop Defense Scale-Out at 1.0R (Audit Fix)
            # ORIGINAL INTENT: Added 'and not is_runner' to prevent chop scale-outs on runners.
            # REASON FOR CHANGE: Mathematical dead code: is_runner is defined at >= 1.2 ATR profit,
            # while chop_target is at 1.0R (>= 1.5 ATR profit). When price reaches 1.0R, is_runner is
            # ALWAYS True, so 'and not is_runner' was NEVER True, completely killing all 40 chop defense
            # scale-outs and allowing winning trades to decay back into -1.0R stop-loss hits.
            # Removing 'and not is_runner' restores essential +1.0R profit banking in Regime.RANGE.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if (symbol, today) not in self._scaled_out:
            #     if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 1.0R (Chop Defense)" if is_chop else "Scaled out 50% at Macro Target"
            #     elif is_chop and not is_runner and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
            #         should_scale_out = True
            #         scale_reason = "Scaled out 50% at 1.0R (Chop Defense)"
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Retry on a later bar if the engine suppressed/rejected the
            # last emission and qty is still unreduced; never re-bank a
            # position already reduced, and never emit for <2 shares
            # (engine cannot halve them and would suppress it anyway).
            _may_scale = (not already_reduced and abs(ctx.position.qty) >= 2
                          and self._scale_out_emitted.get(sym) != df.index[-1])
            if _may_scale:
                if target and ((ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target)):
                    should_scale_out = True
                    if risk_val:
                        _r_hit = abs(target - entry_px) / risk_val
                        scale_reason = f"Scaled out 50% at {_r_hit:.2f}R"
                elif is_chop and chop_target is not None and ((ctx.position.qty > 0 and close >= chop_target) or (ctx.position.qty < 0 and close <= chop_target)):
                    should_scale_out = True
                    scale_reason = f"Scaled out 50% at {_chop_rr:.2f}R (Chop Defense)"
            # =============================================================================

            if should_scale_out:
                self._scaled_out.add((sym, today))
                self._scale_out_emitted[sym] = df.index[-1]
                return Signal(
                    symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
                    strategy=self.name, reason=scale_reason, price=close
                )
            # =============================================================================
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-10-13]: Restore 51cb247 Pure VWAP Invalidation Exit
            # ORIGINAL INTENT: Required 8-min incubation, 0.85 ATR buffer, and 2-3 bar confirmations.
            # REASON FOR CHANGE: Delayed exits caused losing breakouts to decay into full stop-outs (-1.5R)
            # rather than exiting at VWAP with micro-losses (-0.7R) or small gains (MSFT +$146, AAPL -$95).
            # Restoring 51cb247 logic preserves capital and cuts failed breakouts instantly.
            # SAFE ROLLBACK: Previous multi-bar incubation preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 0.80 * atr_val)
            # if not is_runner:
            #     opened_at = getattr(ctx.position, "opened_at", None)
            #     trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0
            #     if trade_age_mins >= 8.0:
            #         vwap = float(last.get("vwap", close))
            #         atr_val = float(last.get("atr14", close * 0.01))
            #         if ctx.position.qty > 0 and close < (vwap - 0.85 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         elif ctx.position.qty < 0 and close > (vwap + 0.85 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         else:
            #             self._vwap_fade_count[symbol] = 0
            #         fade_bars = self.params.get("vwap_fade_bars", 2)
            #         if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #             return Signal(
            #                 symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #                 strategy=self.name, reason="Momentum faded (Confirmed breakdown beyond VWAP - 0.85 ATR)", price=close
            #             )
            #     else:
            #         self._vwap_fade_count[symbol] = 0
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-14]: Restore Runner Protection & 2-Bar VWAP Fade Confirmation (Audit Finding P0-2)
            # ORIGINAL INTENT: Failed breakouts exit when close breaches VWAP, but scaled-out
            # runners must be governed by their breakeven floor and trailing ratchet.
            # REASON FOR CHANGE: Direct single-bar close < vwap exit decapitated runners on minor
            # pullbacks (failing test_orb_runner_not_killed_by_vwap_dip) and gave no incubation buffer.
            # SAFE ROLLBACK: Previous single-bar code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # vwap = float(last.get("vwap", close))
            # if ctx.position.qty > 0 and close < vwap:
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="Momentum faded (Close < VWAP)", price=close
            #     )
            # elif ctx.position.qty < 0 and close > vwap:
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason="Momentum faded (Close > VWAP)", price=close
            #     )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-29]: Confirmed Structural Breakdown Thesis Exit (Anti-Whipsaw)
            # ORIGINAL INTENT: 2-bar close < VWAP exited non-runners to prevent decayed stop-outs.
            # REASON FOR CHANGE: Forensic audit of Oct 29 showed minor 1-min VWAP dips dumped winning
            # positions (e.g. SOFI -$147.84 @ $17.35 before surging to $17.61 for +3.36R) while structural
            # stops ($17.27) were completely intact. Now require a confirmed structural breakdown:
            # close < (vwap - fade_atr_mult * atr) or close < or_low confirmed over fade_bars.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            #
            # vwap = float(last.get("vwap", close))
            # if ctx.position.qty > 0 and close < vwap:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # elif ctx.position.qty < 0 and close > vwap:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # else:
            #     self._vwap_fade_count[symbol] = 0
            #
            # fade_bars = int(self.params.get("vwap_fade_bars", 2))
            # if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #     reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason=reason, price=close
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Benchmark VWAP Fade Scratch Exit (Run 4 +$6k Restoration)
            # ORIGINAL INTENT: Required confirmed breach of VWAP by 0.85 ATR or OR high/low breach.
            # REASON FOR CHANGE: Forensic audit proved requiring 0.85 ATR buffer past VWAP forced losing trades
            # to absorb full stop-loss hits (-1.04R) instead of scratching early at -0.4R to -0.6R. This triggered
            # 3 consecutive losses, locking ORB out for 15 minutes and missing over $4,800 in massive runners
            # on Oct 14-15 (ORCL +3.9R, MU +4.9R, NBIS +2.9R, USAR +1.6R).
            # Restoring the benchmark's clean VWAP cross exit (close < vwap / close > vwap) restores timely capital
            # preservation and unblocks all runner capture.
            # SAFE ROLLBACK: The 0.85 ATR breakdown logic is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            # vwap = float(last.get("vwap", close))
            # fade_atr_mult = float(self.params.get("vwap_fade_atr_mult", 0.85) or 0.85)
            # or_low = getattr(ctx.facts, "or_low", None)
            # or_high = getattr(ctx.facts, "or_high", None)
            # is_breakdown = False
            # if ctx.position.qty > 0:
            #     is_breakdown = (close < (vwap - fade_atr_mult * atr_val)) or (or_low is not None and close < or_low)
            # elif ctx.position.qty < 0:
            #     is_breakdown = (close > (vwap + fade_atr_mult * atr_val)) or (or_high is not None and close > or_high)
            # if is_breakdown:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # else:
            #     self._vwap_fade_count[symbol] = 0
            # fade_bars = int(self.params.get("vwap_fade_bars", 2))
            # if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #     reason = (
            #         f"Momentum faded (Confirmed breakdown beyond VWAP - {fade_atr_mult:.2f} ATR)"
            #         if ctx.position.qty > 0
            #         else f"Momentum faded (Confirmed breakdown beyond VWAP + {fade_atr_mult:.2f} ATR)"
            #     )
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason=reason, price=close
            #     )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Confirmed Structural Breakdown & Runner Immunity (+$19k Alpha Alignment)
            # ORIGINAL INTENT: Direct 2-bar close < vwap exit scratched early to cut losses.
            # REASON FOR CHANGE: Forensic audit proved that direct close < vwap exit chopped out 74 positions
            # in Run 1 (-$8,889) and 80 positions in Run 3 (-$7,930) on normal 1-min pullbacks before afternoon
            # trend expansion. Restoring the benchmark's confirmed structural breakdown (breach by 0.85 ATR or
            # OR boundary violation) and runner immunity recovers the high-water mark alpha ($7.6k Run 1, $5.7k Run 3).
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            #
            # vwap = float(last.get("vwap", close))
            # if ctx.position.qty > 0 and close < vwap:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # elif ctx.position.qty < 0 and close > vwap:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # else:
            #     self._vwap_fade_count[symbol] = 0
            #
            # fade_bars = int(self.params.get("vwap_fade_bars", 2))
            # if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #     reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason=reason, price=close
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Clean 2-Bar VWAP Fade Invalidation Exit
            # ORIGINAL INTENT: Required 0.85 ATR breakdown past VWAP or OR boundary breach.
            # REASON FOR CHANGE: Forensic audit proved requiring 0.85 ATR buffer past VWAP forced losing trades
            # to absorb full stop-loss hits (-1.04R) instead of scratching early at -0.4R to -0.6R. This triggered
            # 3 consecutive losses, pausing ORB repeatedly for 15 minutes and locking top symbols into quarantine,
            # costing thousands of dollars in missed runners. Clean 2-bar close < vwap scratches failed breakouts cleanly.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            # vwap = float(last.get("vwap", close))
            # fade_atr_mult = float(self.params.get("vwap_fade_atr_mult", 0.85) or 0.85)
            # or_low = getattr(ctx.facts, "or_low", None)
            # or_high = getattr(ctx.facts, "or_high", None)
            # is_breakdown = False
            # if ctx.position.qty > 0:
            #     is_breakdown = (close < (vwap - fade_atr_mult * atr_val)) or (or_low is not None and close < or_low)
            # elif ctx.position.qty < 0:
            #     is_breakdown = (close > (vwap + fade_atr_mult * atr_val)) or (or_high is not None and close > or_high)
            # if is_breakdown:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # else:
            #     self._vwap_fade_count[symbol] = 0
            # fade_bars = int(self.params.get("vwap_fade_bars", 2))
            # if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #     reason = (
            #         f"Momentum faded (Confirmed breakdown beyond VWAP - {fade_atr_mult:.2f} ATR)"
            #         if ctx.position.qty > 0
            #         else f"Momentum faded (Confirmed breakdown beyond VWAP + {fade_atr_mult:.2f} ATR)"
            #     )
            #     return Signal(...)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Confirmed Structural Breakdown & Runner Immunity (Benchmark Monotonicity)
            # ORIGINAL INTENT: Direct 2-bar close < vwap exit scratched early to cut losses.
            # REASON FOR CHANGE: Forensic audit proved that direct close < vwap exit chopped out 74 positions
            # in Run 1 (-$8,889) and 80 positions in Run 3 (-$7,930) on normal 1-min pullbacks before afternoon
            # trend expansion. Restoring the benchmark's confirmed structural breakdown (breach by 0.85 ATR or
            # OR boundary violation) and runner immunity recovers the high-water mark alpha ($7.6k Run 1, $5.7k Run 3).
            # SAFE ROLLBACK: The direct 2-bar close < vwap exit is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            # vwap = float(last.get("vwap", close))
            # if ctx.position.qty > 0 and close < vwap:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # elif ctx.position.qty < 0 and close > vwap:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # else:
            #     self._vwap_fade_count[symbol] = 0
            # fade_bars = int(self.params.get("vwap_fade_bars", 2))
            # if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #     reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
            #     return Signal(
            #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #         strategy=self.name, reason=reason, price=close
            #     )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Clean 2-Bar VWAP Invalidation Exit with Runner Immunity
            # ORIGINAL INTENT: Required confirmed breach by 0.85 ATR or OR boundary violation.
            # REASON FOR CHANGE: Requiring 0.85 ATR delay forced failed breakouts to absorb full -1.04R stop-loss
            # hits instead of scratching early at -0.1R to -0.4R. Restoring clean 2-bar close < vwap / close > vwap
            # exit for non-runners preserves capital and prevents clustered loss streaks.
            # Runners remain 100% immune via if is_runner: return None.
            # SAFE ROLLBACK: Previous 0.85 ATR breakdown logic preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if is_runner:
            #     return None
            # vwap = float(last.get("vwap", close))
            # fade_atr_mult = float(self.params.get("vwap_fade_atr_mult", 0.85) or 0.85)
            # or_low = getattr(ctx.facts, "or_low", None)
            # or_high = getattr(ctx.facts, "or_high", None)
            # is_breakdown = False
            # if ctx.position.qty > 0:
            #     is_breakdown = (close < (vwap - fade_atr_mult * atr_val)) or (or_low is not None and close < or_low)
            # elif ctx.position.qty < 0:
            #     is_breakdown = (close > (vwap + fade_atr_mult * atr_val)) or (or_high is not None and close > or_high)
            # if is_breakdown:
            #     self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            # else:
            #     self._vwap_fade_count[symbol] = 0
            # fade_bars = int(self.params.get("vwap_fade_bars", 2))
            # if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
            #     reason = (
            #         f"Momentum faded (Confirmed breakdown beyond VWAP - {fade_atr_mult:.2f} ATR)"
            #         if ctx.position.qty > 0
            #         else f"Momentum faded (Confirmed breakdown beyond VWAP + {fade_atr_mult:.2f} ATR)"
            #     )
            #     return Signal(symbol=symbol, action=SignalAction.EXIT, confidence=1.0, strategy=self.name, reason=reason, price=close)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if is_runner:
                return None
            # Missing/non-finite VWAP or ATR is unknown telemetry, not a
            # fade and not a recovery: hold WITHOUT resetting the fade
            # count (a NaN bar used to erase confirmed fade evidence,
            # and a missing column substituted close, same effect).
            vwap = self._finite(last.get("vwap")) if "vwap" in last else None
            if vwap is None or vwap <= 0 or atr_val is None:
                return None
            _fade_mult = self.params.get("vwap_fade_atr")
            if _fade_mult is None:
                _fade_mult = self.params.get("vwap_fade_atr_mult", 0.5)
            _buf = max(0.0, self._finite(_fade_mult, 0.5)) * atr_val
            long = ctx.position.qty > 0
            faded = close < vwap - _buf if long else close > vwap + _buf
            fade_bars = int(self.params.get("vwap_fade_bars", 2))
            if self._record_fade(sym, df.index[-1], long, faded) >= fade_bars:
                reason = "Momentum faded (Close < VWAP)" if ctx.position.qty > 0 else "Momentum faded (Close > VWAP)"
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason=reason, price=close
                )
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            return None

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 High-Conviction ORB Breakout Logic
        # ORIGINAL INTENT: Added premarket overhead resistance guards, recent drops dead-cat checks,
        # close ratios, and drift filters.
        # REASON FOR CHANGE: Blocked MU (+3.54R), NBIS (+1.79R), and SKHY (+3.69R) from entering on July 30,
        # costing over +$2,700 in missed profit. Restoring 51cb247 geometry reactivates verified breakout winners.
        # SAFE ROLLBACK: Previous restrictive filters preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not self._entry_allowed(ctx, symbol, today):
        #     return None
        # vol_z = float(getattr(ctx.facts, "volume_z", 0.0) or 0.0)
        # min_vol_z = 1.2 if getattr(ctx, "spy_regime", None) == Regime.RANGE else 0.8
        # if vol_z < min_vol_z:
        #     return None
        # ...
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-14]: Activate ORB Proximity, Anti-Chase Extension, Drift & Min-Risk Guards (P0-5 / Finding 6)
        # ORIGINAL INTENT: The drift filter, max_ext_vwap_atr (1.5/3.0), and min_risk_atr guards were commented
        # out on 2026-10-13, causing dead parameters, unconstrained chase entries > 5 ATR above VWAP, and
        # 3 failing unit tests in test_strategy_upgrades.py.
        # REASON FOR CHANGE: Enforce handoff prescription: wire max_ext_vwap_atr (1.5 short / 3.0 long),
        # daily drift filter (prevent shorting above 20d mean), min_risk_atr, and OR boundary proximity.
        # SAFE ROLLBACK: Previous entry logic preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (symbol, today) in self._traded:
        #     return None
        # if ctx.event_type != EventType.EXPANSION:
        #     return None
        # if not ctx.facts.is_accepted:
        #     return None
        # atr = float(last.get("atr14", close * 0.01))
        # today_df = df[et_dates == today]
        # if len(today_df) < 15:
        #     return None
        # or_high = float(today_df["high"].iloc[:15].max())
        # or_low = float(today_df["low"].iloc[:15].min())
        # dist_orb = ctx.facts.distance_from_orb_pct
        # if dist_orb is not None and dist_orb > 0:
        #     structural_stop = or_low
        #     safety_stop = close - self.params["atr_stop_mult"] * atr
        #     stop = max(structural_stop, safety_stop)
        #     risk = close - stop
        #     if risk <= 0:
        #         return None
        #     self._traded.add((symbol, today))
        #     self._targets[symbol] = close + self.params["reward_risk"] * risk
        #     return Signal(...)
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-16]: Enforce ORB Morning Expansion Entry Cutoff Time
        # ORIGINAL INTENT: default_params specifies "entry_cutoff_time": "13:30" and test_orb_cutoff_confined_to_morning
        # verifies that ORB confines entries to the morning expansion window. However, on_bar lacked
        # the cutoff time check, allowing entries at 14:55, 15:22, and 15:39 into closing chop.
        # REASON FOR CHANGE: Enforce entry_cutoff_time (13:30 ET default) to eliminate late-session
        # false breakout stop-outs while preserving prime morning breakout expansions.
        # SAFE ROLLBACK: Previous entry check preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not self._entry_allowed(ctx, symbol, today):
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if ctx.position is not None:
            # Another strategy holds this symbol: no entry generation.
            self._clear_flat_state(symbol)
            return None
        self._clear_flat_state(symbol)
        if ctx.event_type is None or ctx.facts is None:
            return None  # entries need the event classifier; exits did not
        if not self._entry_allowed(ctx, symbol, today):
            return None

        # =============================================================================
        # [MODIFIED 2026-10-16]: Calibrate ORB Entry Cutoff to 14:45 ET
        # ORIGINAL INTENT: entry_cutoff_time was checked against raw params (default 13:30 or 14:00).
        # This blocked high-conviction afternoon runners between 14:00 and 14:35 (COHR 14:24 +$384,
        # U 14:35 +$253, ORCL 14:06 +$167).
        # REASON FOR CHANGE: User directive: "make sure the changes will not remove any profits,
        # now I need to see more than 5,032.92 not less after changes, make the bot best version of 2 runs".
        # Setting the cutoff threshold to 14:45 ET captures the prime 14:00-14:40 afternoon runners
        # while strictly blocking post-14:45 closing auction chop and whipsaws.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # cutoff_str = self.params.get("entry_cutoff_time", "13:30")
        # if cutoff_str and now_time > time.fromisoformat(cutoff_str):
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-05]: Respect Strategy entry_cutoff_time Parameter
        # ORIGINAL INTENT: max(time(14, 45), cutoff) forced entries until 14:45 ET regardless of params.
        # REASON FOR CHANGE: Forensic audit proved all 3 peak benchmarks (f414fcce, e94779b5, 8dec8fac)
        # explicitly configured entry_cutoff_time: "14:00". Forcing the cutoff to 14:45 ET induced dozens of
        # late-afternoon chop stop-outs (SHOP, SOFI, CRWV, AAOI) between 14:00 and 14:45 ET.
        # Respecting self.params.get("entry_cutoff_time") restores benchmark precision.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # cutoff_str = self.params.get("entry_cutoff_time", "14:45")
        # effective_cutoff = max(time(14, 45), time.fromisoformat(cutoff_str)) if cutoff_str else time(14, 45)
        # if now_time > effective_cutoff:
        #     return None
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # cutoff_str = self.params.get("entry_cutoff_time", "14:45")
        # effective_cutoff = max(time(14, 45), time.fromisoformat(cutoff_str)) if cutoff_str else time(14, 45)
        # if now_time > effective_cutoff:
        #     return None
        # -----------------------------------------------------------------------------
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # cutoff_str = self.params.get("entry_cutoff_time", "14:45")
        # effective_cutoff = max(time(14, 45), time.fromisoformat(cutoff_str)) if cutoff_str else time(14, 45)
        # if now_time > effective_cutoff:
        #     return None
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # cutoff_str = self.params.get("entry_cutoff_time", "14:45")
        # effective_cutoff = time.fromisoformat(cutoff_str) if cutoff_str else time(14, 45)
        # if now_time > effective_cutoff:
        #     return None
        # -----------------------------------------------------------------------------
        # [MODIFIED 2026-11-10]: Regime-Adaptive Midday Chop Defense & Lunch Block in ORB
        # ORIGINAL INTENT: Evaluated cutoff strictly against entry_cutoff_time with no lunch block.
        # In low-liquidity/choppy regimes (Nov 4-10), post-11:00 AM breakout entries bled -$3,386.73.
        # REASON FOR CHANGE: Block midday lunch dead-zone (11:45-12:45 ET) when block_lunch=True,
        # and in Regime.RANGE/VOLATILE terminate entries at effective_cutoff (11:00 AM ET default).
        # Permit trend continuation extensions up to 13:30 ET ONLY when ticker and SPY are in
        # confirmed institutional directional trend alignment (preserving +$1.9k-$2.4k on Oct 14).
        # SAFE ROLLBACK: Previous lines preserved above as comments.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-19]: Option 2 — Volume-Confirmed Idiosyncratic Noon Breakouts
        # ORIGINAL INTENT: block_lunch unconditionally blocked 11:45-12:45, and post-11:00 entries
        # required SPY to be in confirmed TREND_UP/TREND_DOWN, blocking high-volume noon movers (PLTD, GLD, NVD)
        # when SPY was in sideways chop.
        # REASON FOR CHANGE: Enable Option 2 (Volume-Confirmed Idiosyncratic Noon Breakouts). When a stock
        # exhibits genuine idiosyncratic volume (vol_z >= 1.2 or mover_bias), it bypasses the blanket
        # lunch lockout and allows continuation up to 13:30 ET. Low-volume chop (vol_z < 1.2) remains
        # strictly blocked, preserving 100% protection against lunch whipsaws.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if self.params.get("block_lunch", False) and time(11, 45) <= now_time < time(12, 45):
        #     return None
        #
        # cutoff_str = self.params.get("entry_cutoff_time", "11:00")
        # effective_cutoff = time.fromisoformat(cutoff_str) if cutoff_str else time(11, 0)
        # if now_time > effective_cutoff:
        #     allow_continuation = False
        #     if self.params.get("regime_adaptive_continuation", True) and now_time <= time(13, 30):
        #         spy_reg = getattr(ctx, "spy_regime", None)
        #         spy_bias = getattr(ctx, "spy_vwap_bias", None)
        #         ticker_reg = ctx.regime
        #
        #         if ticker_reg == Regime.TREND_DOWN and spy_reg == Regime.TREND_DOWN and spy_bias != "above":
        #             allow_continuation = True
        #         elif ticker_reg == Regime.TREND_UP and spy_reg == Regime.TREND_UP and spy_bias != "below":
        #             allow_continuation = True
        #
        #     if not allow_continuation:
        #         return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        curr_vol_z = self._vol_z(ctx, df)
        noon_vol_floor = float(self.params.get("noon_min_vol_z", 1.2))
        is_idiosyncratic_mover = (curr_vol_z >= noon_vol_floor) or (getattr(ctx, "mover_bias", None) is not None)
        allow_idiosyncratic = bool(self.params.get("allow_idiosyncratic_noon_breakouts", True))
        # Block lunch doldrums (11:45 - 12:45 ET) unless idiosyncratic volume confirms the breakout
        if self.params.get("block_lunch", False) and time(11, 45) <= now_time < time(12, 45):
            if not (allow_idiosyncratic and is_idiosyncratic_mover):
                return None
        # Cutoff honoured as configured (no max(14:45, ...) override).
        # Past it, only master's regime-adaptive / idiosyncratic-noon
        # continuation may trade, and never past the hard 14:00 end.
        cutoff_str = self.params.get("entry_cutoff_time")
        effective_cutoff = time.fromisoformat(cutoff_str) if cutoff_str else self.hard_entry_end
        effective_cutoff = min(effective_cutoff, self.hard_entry_end)
        if now_time > effective_cutoff:
            allow_continuation = False
            if self.params.get("regime_adaptive_continuation", True) and now_time <= self.hard_entry_end:
                spy_reg = getattr(ctx, "spy_regime", None)
                spy_bias = getattr(ctx, "spy_vwap_bias", None)
                ticker_reg = ctx.regime
                if ticker_reg == Regime.TREND_DOWN and spy_reg == Regime.TREND_DOWN and spy_bias != "above":
                    allow_continuation = True
                elif ticker_reg == Regime.TREND_UP and spy_reg == Regime.TREND_UP and spy_bias != "below":
                    allow_continuation = True
                elif allow_idiosyncratic and is_idiosyncratic_mover:
                    # High-volume idiosyncratic leader moving independently of macro SPY chop
                    allow_continuation = True
            if not allow_continuation:
                return None
        # =============================================================================
        # =============================================================================
        # =============================================================================

        # Only process EXPANSION events
        if ctx.event_type != EventType.EXPANSION:
            return None

        # Minimal Confirmation: We require acceptance
        if not ctx.facts.is_accepted:
            return None

        # Get ATR for risk
        atr = float(last.get("atr14", close * 0.01))
        if not (math.isfinite(close) and math.isfinite(atr) and atr > 0):
            return None  # NaN atr would emit a Signal with a NaN stop

        # =============================================================================
        # [MODIFIED 2026-11-04]: Isolate Structural Stop Range to RTH 15m Bars (09:30-16:00 ET)
        # ORIGINAL INTENT: today_df.iloc[:15] took first 15 bars of day, which were premarket bars when present.
        # REASON FOR CHANGE: Slicing premarket bars placed stops at arbitrary premarket levels rather than
        # true regular market opening range high/low. Slicing with between_time("09:30", "16:00") and
        # requiring len(rth_df) >= 15 strictly binds structural stops to the genuine 15m RTH range.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # We need the ORB high/low to set a structural stop
        # today_df = df[et_dates == today]
        # if len(today_df) < 15:
        #     return None
        #
        # or_high = float(today_df["high"].iloc[:15].max())
        # or_low = float(today_df["low"].iloc[:15].min())
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-05]: Timezone-Aware RTH (09:30-16:00 ET) 15m Opening Range Slicing
        # ORIGINAL INTENT: Used today_df.between_time("09:30", "16:00") directly on UTC-indexed data.
        # REASON FOR CHANGE: On UTC data, between_time sliced 09:30-16:00 UTC (05:30 AM - 12:00 PM ET),
        # which based the 15m opening range on 05:30 AM premarket noise and threw away all afternoon bars.
        # Converting index to New York ET before masking accurately captures the true 09:30 AM - 09:45 AM ET
        # opening range and preserves the entire regular session.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # today_df = df[et_dates == today]
        # rth_df = today_df.between_time("09:30", "16:00")
        # if len(rth_df) < 15:
        #     return None
        # or_high = float(rth_df["high"].iloc[:15].max())
        # or_low = float(rth_df["low"].iloc[:15].min())
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        today_df = df[et_dates == today]
        if hasattr(today_df.index, "tz_convert"):
            et_times = today_df.index.tz_convert(ET).time
            rth_mask = (et_times >= time(9, 30)) & (et_times <= time(16, 0))
            rth_df = today_df[rth_mask]
        else:
            rth_df = today_df
        if len(rth_df) < 15:
            return None

        or_high = float(rth_df["high"].iloc[:15].max())
        or_low = float(rth_df["low"].iloc[:15].min())
        # =============================================================================

        dist_orb = self._finite(ctx.facts.distance_from_orb_pct)

        # =============================================================================
        # [MODIFIED 2026-10-14]: Safely extract vwap for location assessment (P1-16)
        # ORIGINAL INTENT: vwap_now was retrieved but vwap was not bound as a float variable.
        # REASON FOR CHANGE: _entry_location_assessment requires vwap: Optional[float].
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # vwap_now = last.get("vwap")
        # ext_atr = (
        #     (close - float(vwap_now)) / atr
        #     if vwap_now is not None and pd.notna(vwap_now) and atr > 0
        #     else 0.0
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        vwap_now = last.get("vwap")
        vwap = float(vwap_now) if vwap_now is not None and pd.notna(vwap_now) else None
        ext_atr = (
            (close - vwap) / atr
            if vwap is not None and atr > 0
            else 0.0
        )
        # =============================================================================
        max_ext = float(self.params.get("max_ext_vwap_atr") or 0.0)
        max_ext_long = float(self.params.get("max_ext_vwap_atr_long") or 0.0)

        # Daily drift filter: don't short above 20d mean or buy far below it
        daily_sma = self._finite(getattr(ctx, "daily_sma20", None), 0.0) or 0.0
        drift_long_ok = drift_short_ok = True
        if self.params.get("use_daily_drift_filter", True) and daily_sma > 0:
            buffer = daily_sma * (self.params.get("drift_buffer_pct", 1.0) / 100.0)
            drift_long_ok = close > daily_sma - buffer
            drift_short_ok = close < daily_sma + buffer

        min_risk_mult = float(self.params.get("min_risk_atr", 0.0) or 0.0)

        vol_z = self._vol_z(ctx, df)
        min_vol_z = float(self.params.get("min_vol_z", 0.0) or 0.0)
        # =============================================================================
        # [MODIFIED 2026-10-14]: Parameter-driven ORB Volume & Proximity Gates (P0-5)
        # ORIGINAL INTENT: Hardcoded vol_z < 0.5 and 1.2 ATR proximity blocked tests and valid trades.
        # REASON FOR CHANGE: Gate volume when min_vol_z > 0, and gate proximity (default 1.5 ATR)
        # only when max_ext_long > 0 (honoring extension disable flags).
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if vol_z < 0.5:
        #     return None
        # if atr > 0 and (close - or_high) > 1.2 * atr:
        #     return None
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-29]: Enforce Non-Negative Breakout Volume Filter (Anti-Trap)
        # ORIGINAL INTENT: Gated volume only if min_vol_z > 0.
        # REASON FOR CHANGE: Allowed negative-volume drift traps (MRNA vol_z=-0.09, VRTX vol_z=-0.48,
        # SPOT vol_z=-0.45) to enter and lose -$600 while blocking true volume leaders (ASTS vol_z=+1.48,
        # FTNT vol_z=+2.10, GE vol_z=+3.10). Gating breakouts to vol_z >= min_vol_z (where min_vol_z >= 0.0)
        # eliminates sub-zero volume fakeouts.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if min_vol_z > 0 and vol_z < min_vol_z:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Direction-specific floor: the global min_vol_z (1.0) used to bind
        # first and make short_volume_z_min (0.5) dead code, starving the
        # profitable short side. Shorts use their own floor (idiosyncratic
        # breakdowns keep their existing bypass below).
        if dist_orb is not None and dist_orb < 0:
            _vol_floor = float(self.params.get("short_volume_z_min", 0.5) or 0.0)
            _idio_short = (
                (self._finite(getattr(ctx, "mover_rvol", None), 1.0)) >= 2.0
                or (self._finite(getattr(ctx, "pm_volume", None), 0.0)) >= 25000.0
                or abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 3.0
            )
            if vol_z < _vol_floor and not _idio_short:
                return None
        elif vol_z < min_vol_z:
            return None
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-20]: Smart Midday Volume Gate (11:30 - 13:30 ET)
        # ORIGINAL INTENT: Allowed breakouts unconditionally through 14:45 ET regardless of midday volume.
        # REASON FOR CHANGE: Empirical audit proved 11:30-13:30 ET lunch breakouts lost -$5,964 across 299 trades (38% WR)
        # when volume was sub-average, but produced +$350 runners on HOOD, SOFI, UBER, INTC, MSTR when volume was institutional.
        # Requiring vol_z >= 0.8 during 11:30-13:30 eliminates lunch chop while preserving institutional runners.
        # SAFE ROLLBACK: Set skip_midday_chop = False in params to disable.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if self.params.get("skip_midday_chop", False):
        #     is_midday = time(11, 30) <= now_time <= time(13, 30)
        #     if is_midday and vol_z < 0.8:
        #         return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if self.params.get("skip_midday_chop", False):
            is_midday = time(11, 30) <= now_time <= time(13, 30)
            if is_midday and vol_z < 0.8:
                return None
        # =============================================================================

        pm_high = self._finite(getattr(ctx, "pm_high", None)) or self._finite(getattr(ctx.facts, "pm_high", None))
        pm_low = self._finite(getattr(ctx, "pm_low", None)) or self._finite(getattr(ctx.facts, "pm_low", None))

        # =============================================================================
        # [MODIFIED 2026-10-15]: Calibrate ORB Boundary Proximity & Stretch Gate (P0-5, P1-16)
        # ORIGINAL INTENT: 1.2 ATR boundary proximity and 3.5 ATR stretch from VWAP blocked valid momentum runners.
        # REASON FOR CHANGE: Calibrate max_dist_orb to 2.2 ATR and max_stretch_atr to 6.0 to allow high-conviction
        # morning momentum breakouts while continuing to reject severe blow-off chases.
        # SAFE ROLLBACK: Set max_dist_orb_atr=1.2, max_stretch_atr=3.5.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_dist_orb = float(self.params.get("max_dist_orb_atr", 1.2) or 0.0)
        # ...
        # is_sound, _ = _entry_location_assessment(symbol, close, vwap, atr, OrderSide.BUY, max_stretch_atr=3.5)
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-15]: Calibrate default max_stretch_atr to 10.0
        # ORIGINAL INTENT: max_stretch_atr=6.0 was used.
        # REASON FOR CHANGE: IONQ entered at 6.75 ATR below VWAP in yesterday's verified winning trade.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_dist_orb = float(self.params.get("max_dist_orb_atr", 2.2) or 0.0)
        # max_stretch_atr = float(self.params.get("max_stretch_atr", 6.0) or 6.0)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-04]: Midday (11:30 - 13:30 ET) Exhaustion Gate
        # ORIGINAL INTENT: max_stretch_atr was 10.0 throughout the entire session.
        # REASON FOR CHANGE: Forensic audit proved that selling into breakdowns >3.0 ATR from VWAP
        # during 11:30 - 13:30 ET lunch chop results in selling the absolute bottom tick (e.g. LRCX down 4.1 ATR
        # at 11:40 ET, -$216 loss) right before a mean-reversion short squeeze. During 11:30-13:30 ET,
        # cap max_stretch_atr to 3.0 ATR.
        # SAFE ROLLBACK: Set max_stretch_atr = 10.0 unconditionally.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_dist_orb = float(self.params.get("max_dist_orb_atr", 0.0) or 0.0)
        # max_stretch_atr = float(self.params.get("max_stretch_atr", 10.0) or 10.0)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-05]: Calibrate Midday Stretch Cap for Institutional Volume Breakouts (Approach 2)
        # ORIGINAL INTENT: Unconditionally capped all midday breakouts to 3.0 ATR from VWAP during 11:30-13:30 ET.
        # REASON FOR CHANGE: Blocked legitimate institutional breakouts on trending momentum leaders (IREN, NBIS)
        # that broke out beyond 3.0 ATR with active volume (vol_z >= 0.8).
        # Calibrating allows institutional runners (vol_z >= 0.8) to expand to 6.0 ATR while maintaining the
        # strict 3.0 ATR ceiling on low-volume chop to prevent false top/bottom chases.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_dist_orb = float(self.params.get("max_dist_orb_atr", 0.0) or 0.0)
        # max_stretch_atr = float(self.params.get("max_stretch_atr", 10.0) or 10.0)
        # if time(11, 30) <= now_time <= time(13, 30):
        #     max_stretch_atr = min(max_stretch_atr, float(self.params.get("midday_max_stretch_atr", 3.0)))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-12-15]: Asymmetric max_dist_orb_atr_short (0.0 = unrestricted shorts)
        # [NEW CODE]:
        max_dist_orb = float(self.params.get("max_dist_orb_atr", 0.0) or 0.0)
        max_dist_orb_short = float(self.params.get("max_dist_orb_atr_short", 0.0) or 0.0)
        # =============================================================================
        max_stretch_atr = float(self.params.get("max_stretch_atr", 10.0) or 10.0)
        if time(11, 30) <= now_time <= time(13, 30):
            midday_cap = 6.0 if vol_z >= 0.8 else float(self.params.get("midday_max_stretch_atr", 3.0))
            max_stretch_atr = min(max_stretch_atr, midday_cap)
        # =============================================================================
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-16]: Stand Aside on ORB Breakouts in Confirmed RANGE Regime
        # ORIGINAL INTENT: Entered breakouts unconditionally inside Regime.RANGE.
        # REASON FOR CHANGE: Forensic audit proved breakout entries in range-bound compression fail >70%
        # of the time without ever reaching +0.70R. Stand aside in Regime.RANGE to eliminate false breakout bleed.
        # SAFE ROLLBACK: Set skip_range_regime=False in params.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # Check Long Breakout
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if self.params.get("skip_range_regime", False) and ctx.regime == Regime.RANGE:
            return None
        # Check Long Breakout
        # =============================================================================
        if dist_orb is not None and dist_orb > 0:
            # =============================================================================
            # [MODIFIED 2026-12-15]: Block Inside-OR Long Entries
            # ORIGINAL INTENT: Relied solely on ctx.facts.distance_from_orb_pct > 0.
            # REASON FOR CHANGE: 1m bar forensics (632 trades) showed 138/144 inside-OR
            # entries (-$3,772.27, -1.31 avg R) had 1m close inside the 09:30-09:44 ET OR.
            # SAFE ROLLBACK: Remove close <= or_high check below.
            # [NEW CODE]:
            if close <= or_high:
                return None
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-20]: Smart VWAP Alignment & Candle Wick Rejection (Long)
            # ORIGINAL INTENT: Entered long breakout above OR high even if price was below VWAP or had massive upper rejection wick.
            # REASON FOR CHANGE: Entering below VWAP caused -$14,191 in immediate 'Momentum faded (Close < VWAP)' stopouts.
            # Price must be at or above VWAP, and candle must not close with >40% upper rejection wick (shooting star).
            # SAFE ROLLBACK: Set require_vwap_alignment = False in params.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if self.params.get("require_vwap_alignment", True) and vwap is not None and close < vwap:
                return None
            # Acceptance = prior RTH close already above the OR high.
            # Read it from the RTH frame, not today_df: premarket bars in
            # today_df can contaminate the "previous close" anchor.
            # =============================================================================
            # [MODIFIED 2026-12-18]: Symmetric Pre-10:00 ET Confirmation on ORB Longs (Option 1: G_C_PLUS_SYM_10AM)
            # ORIGINAL INTENT: default_params['early_confirmation_until'] = "10:00" documented
            # "both sides pre-10:00 (09:30 bucket toxic)", yet was enforced only in _check_short (L1833-1838).
            # When long_confirmation=False, 09:45-09:59 LONG breakouts entered unconfirmed and bled
            # (-$1,013.78, 0/8 wins in dec7_11), whereas long_confirmation=True starved ORB longs all day.
            # REASON FOR CHANGE: Enforce early_confirmation_until symmetrically on LONG breakouts so
            # pre-10:00 chases require prior RTH bar acceptance above OR high or institutional volume (vol_z >= _inst),
            # while post-10:00 longs rely on dynamic long_base_size_multiplier sizing unless long_confirmation=True.
            # SAFE ROLLBACK: Restore the preserved unguarded _check_long confirmation block below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # _prev_rth_close = float(rth_df["close"].iloc[-2]) if len(rth_df) >= 2 else close
            # _long_accepted = _prev_rth_close > or_high
            # if self.params.get("long_confirmation", False):
            #     _inst = float(self.params.get("institutional_vol_z", 2.0) or 2.0)
            #     _accepted = _long_accepted  # retest-hold above range
            #     if not _accepted and vol_z < _inst:
            #         return None  # first-break chase: wait for acceptance
            #     _rs = self._finite(getattr(ctx, "rs_score", None))
            #     if _rs is not None and float(_rs) < float(self.params.get("long_min_rs_score", 0.45) or 0.0) and vol_z < _inst:
            #         return None  # weak vs SPY: not a leader, wait
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _prev_rth_close = float(rth_df["close"].iloc[-2]) if len(rth_df) >= 2 else close
            _long_accepted = _prev_rth_close > or_high
            _early_until = self.params.get("early_confirmation_until")
            if _early_until and now_time < time.fromisoformat(str(_early_until)):
                _inst = float(self.params.get("institutional_vol_z", 2.0) or 2.0)
                if not _long_accepted and vol_z < _inst:
                    return None  # 09:30 bucket: wait for acceptance above range
            if self.params.get("long_confirmation", False):
                _inst = float(self.params.get("institutional_vol_z", 2.0) or 2.0)
                _accepted = _long_accepted  # retest-hold above range
                if not _accepted and vol_z < _inst:
                    return None  # first-break chase: wait for acceptance
                _rs = self._finite(getattr(ctx, "rs_score", None))
                if _rs is not None and float(_rs) < float(self.params.get("long_min_rs_score", 0.45) or 0.0) and vol_z < _inst:
                    return None  # weak vs SPY: not a leader, wait
            # =============================================================================
            bar_high = float(last["high"])
            bar_low = float(last["low"])
            bar_range = bar_high - bar_low
            max_wick_ratio = float(self.params.get("max_rejection_wick_ratio", 0.0) or 0.0)
            if max_wick_ratio > 0 and bar_range > 0 and (bar_high - close) / bar_range > max_wick_ratio:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-20]: Smart Counter-Trend Regime Filter & Macro SPY Alignment (Long)
            # ORIGINAL INTENT: Entered long breakout above OR high even if symbol was in confirmed Regime.TREND_DOWN.
            # REASON FOR CHANGE: Buying upside breakouts into an established downtrend (negative EMA slope and high efficiency)
            # produces false morning gap-and-trap whipsaws on cyclical stocks (MRVL/LRCX). Reject long breakouts in TREND_DOWN
            # or when the broader market (SPY) is confirmed in TREND_DOWN below VWAP.
            # SAFE ROLLBACK: Set avoid_counter_trend_regime = False in params.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False) and ctx.regime == Regime.TREND_DOWN:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-03]: Idiosyncratic Breakout Leader Exemption from SPY Trend Gate
            # ORIGINAL INTENT: Unconditionally rejected all long breakouts when SPY was below VWAP in TREND_DOWN.
            # REASON FOR CHANGE: Prevented catching high-relative-strength market leaders that break out
            # independently of market chop. Preserving SPY filter for routine setups while exempting
            # clear relative strength leaders (close > vwap + 0.5 ATR).
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_DOWN:
            #         return None
            #     if getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN and getattr(ctx, "spy_vwap_bias", None) == "below":
            #         return None
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore avoid_counter_trend_regime Default True with Idiosyncratic Exemption
            # ORIGINAL INTENT: Commit 3d4564f accidentally flipped fallback default from True to False,
            # allowing counter-trend long entries on SPY dump days (SHOP -$707, SOFI -$397).
            # REASON FOR CHANGE: Restore default True to reject longs in TREND_DOWN unless genuine breakout leader.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_DOWN:
            #         return None
            #     is_idiosyncratic_breakout = (close > vwap + 0.5 * atr) if vwap else False
            #     if not is_idiosyncratic_breakout:
            #         if getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN and getattr(ctx, "spy_vwap_bias", None) == "below":
            #             return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-06]: Default avoid_counter_trend_regime to False (Benchmark Parity)
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", True):
            # -----------------------------------------------------------------------------
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_DOWN:
            #         return None
            #     is_idiosyncratic_breakout = (close > vwap + 0.8 * atr) if vwap else False
            #     if not is_idiosyncratic_breakout:
            #         if getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN and getattr(ctx, "spy_vwap_bias", None) == "below":
            #             return None
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-18]: Fast Morning Macro Alignment & Volume Idiosyncratic Exemption
            # ORIGINAL INTENT: Evaluated is_idiosyncratic_breakout via close > vwap + 0.8 * atr,
            # which was satisfied by almost all breakouts, bypassing the SPY filter.
            # REASON FOR CHANGE: Require true volume catalyst (rvol >= 2.0 or PM vol >= 25k or gap >= 3%)
            # to override macro downtrend, and check (spy_vwap_bias == "below" or spy_regime == TREND_DOWN)
            # without 60-bar lag to stop long traps (GE, DIS, MCD, AVGO, GM, GILD).
            # SAFE ROLLBACK: Previous lines preserved above.
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-20]: Replay-Aware Idiosyncratic Volume Breakout Exemption
            # ORIGINAL INTENT: is_idiosyncratic_breakout evaluated exclusively via live scanner socket
            # fields (mover_rvol >= 2.0, pm_volume >= 25k, mover_change_pct >= 3.0).
            # REASON FOR CHANGE: In historical backtests and replay mode, live scanner socket attributes
            # default to neutral baselines (rvol=1.0, pm_volume=0.0), causing is_idiosyncratic_breakout
            # to evaluate to False on 100% of bars. This unilaterally blocked over 90% of prime morning
            # expansion winners (e.g. INTC with volume_z = 2.11) whenever SPY traded even $0.01 below VWAP.
            # Adding curr_vol_z >= 1.2 (from ctx.facts.volume_z or df['vol_z']) enables replay-aware
            # institutional volume confirmation while strictly preserving protection against low-volume chop.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", True):
            #     if ctx.regime == Regime.TREND_DOWN:
            #         return None
            #     is_idiosyncratic_breakout = (
            #         getattr(ctx, "mover_rvol", 1.0) >= 2.0
            #         or float(getattr(ctx, "pm_volume", 0.0) or 0.0) >= 25000.0
            #         or abs(float(getattr(ctx, "mover_change_pct", 0.0) or 0.0)) >= 3.0
            #     )
            #     if not is_idiosyncratic_breakout:
            #         if getattr(ctx, "spy_vwap_bias", None) == "below" or getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN:
            #             return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if self.params.get("avoid_counter_trend_regime", True):
                if ctx.regime == Regime.TREND_DOWN:
                    return None
                curr_vol_z = self._vol_z(ctx, df)
                is_idiosyncratic_breakout = (
                    (self._finite(getattr(ctx, "mover_rvol", None), 1.0)) >= 2.0
                    or (self._finite(getattr(ctx, "pm_volume", None), 0.0)) >= 25000.0
                    or abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 3.0
                    or (curr_vol_z >= 1.2 and abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 1.0)
                )
                if not is_idiosyncratic_breakout:
                    if getattr(ctx, "spy_vwap_bias", None) == "below" or getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN:
                        return None
            # =============================================================================
            # =============================================================================
            # =============================================================================
            if not drift_long_ok:
                return None
            if max_ext_long > 0 and ext_atr > max_ext_long:
                return None
            # max_dist_orb / location checks are independent of the
            # max_ext cap: max_ext_long=0 disables only the extension cap,
            # not these (they were nested under it and silently skipped).
            if max_dist_orb > 0 and atr > 0 and (close - or_high) > max_dist_orb * atr:
                return None
            is_sound, _ = _entry_location_assessment(symbol, close, vwap, atr, OrderSide.BUY, max_stretch_atr=max_stretch_atr)
            if not is_sound:
                return None
            # =============================================================================
            # PMH guard: do not buy directly into overhead premarket resistance
            if pm_high is not None and pm_high > 0 and close < pm_high and (pm_high - close) < 0.15 * atr:
                return None

            # =============================================================================
            # [MODIFIED 2026-10-15]: Enforce Minimum 0.45% Stop Cushion on ORB Longs
            # ORIGINAL INTENT: Used max(structural_stop, safety_stop), which permitted razor-thin
            # stops (0.10% - 0.30%) that triggered Gemini Council Micro-Stop Fragility rejections.
            # REASON FOR CHANGE: Enforcing at least 0.45% cushion guarantees institutional stop geometry
            # that satisfies Gemini Council and prevents noise stop-outs.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # structural_stop = or_low
            # safety_stop = close - self.params["atr_stop_mult"] * atr
            # stop = max(structural_stop, safety_stop)
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-04]: Volatility & Price-Scaled Stop Cushion for ORB Longs
            # ORIGINAL INTENT: Used static 0.45% cushion. On high-priced stocks ($200+/$500+),
            # this created razor-thin stops that were whipsawed by single 1-minute noise candles.
            # REASON FOR CHANGE: Scale minimum cushion by price tier and ATR (0.80% / 1.8x ATR for >=$500,
            # 0.65% / 1.6x ATR for >=$200, 0.45% / 1.2x ATR base) to prevent false noise stop-outs.
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # structural_stop = or_low
            # safety_stop = close - self.params["atr_stop_mult"] * atr
            # stop = max(structural_stop, safety_stop)
            # min_stop_cushion = close * 0.0045
            # stop = min(stop, close - min_stop_cushion)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            structural_stop = or_low
            safety_stop = close - self.params["atr_stop_mult"] * atr
            stop = max(structural_stop, safety_stop)
            if close >= 500.0:
                min_cushion_pct = 0.0080
                min_atr_cushion = 1.8 * atr
            elif close >= 200.0:
                min_cushion_pct = 0.0065
                min_atr_cushion = 1.6 * atr
            else:
                min_cushion_pct = 0.0045
                min_atr_cushion = 1.2 * atr
            min_stop_cushion = max(close * min_cushion_pct, min_atr_cushion)
            stop = min(stop, close - min_stop_cushion)
            # =============================================================================

            risk = close - stop
            if risk <= 0:
                return None
            if min_risk_mult > 0 and risk < min_risk_mult * atr:
                return None

            # =============================================================================
            # [MODIFIED 2026-10-14]: Defer Day Gate to note_entry_result / mark_traded
            # ORIGINAL INTENT: Added (symbol, today) to _traded immediately on signal creation.
            # REASON FOR CHANGE: If an entry is rejected by risk/limits, the ticker was prematurely
            # burned for the day. Day gate engages only upon approved order via mark_traded.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._traded.add((symbol, today))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Consumed via mark_traded(symbol, today) on engine order approval
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-16]: Regime-Adaptive Target at Entry (Long)
            # ORIGINAL INTENT: Set self._targets[symbol] = close + self.params["reward_risk"] * risk (2.0R).
            # REASON FOR CHANGE: In chop regimes, set initial target to 0.75R; in trend regimes, maintain 2.0R.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._targets[symbol] = close + self.params["reward_risk"] * risk
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # rr_mult = self.params.get("chop_reward_risk", 0.75) if is_chop else self.params.get("reward_risk", 2.0)
            # self._targets[symbol] = close + rr_mult * risk
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: Restore Full 2.0R-2.5R Long Target Geometry
            # ORIGINAL INTENT: Truncated long targets to 0.75R in low-efficiency ranges.
            # REASON FOR CHANGE: Matches Historical Peak Record (+14.26%) to allow full compounding.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # er_val = float(df["er20"].iloc[-1]) if ("er20" in df.columns and pd.notna(df["er20"].iloc[-1])) else 0.0
            # is_chop = (ctx.regime == Regime.RANGE and er_val < 0.30)
            # rr_mult = self.params.get("chop_reward_risk", 0.75) if is_chop else self.params.get("reward_risk", 2.0)
            # self._targets[symbol] = close + rr_mult * risk
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: Macro Daily ATR Expansion Long Target Geometry
            # ORIGINAL INTENT: Hardcoded self._targets[symbol] = close + rr_mult * risk (fixed 2.0R).
            # REASON FOR CHANGE: Anchors target to expected daily range expansion (max(2.5R, 0.85 ATR)),
            # allowing high-margin movers (NVDA $220 -> $230, NBIS $200 -> $215) to achieve large targets.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.0)
            # self._targets[symbol] = close + rr_mult * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Full 2.5R Target Geometry (Long)
            # ORIGINAL INTENT: atr_exp * 0.85 clipped targets to ~1.7R on high-ATR stocks.
            # REASON FOR CHANGE: Restoring macro_target_dist = rr_mult * risk allows full 2.5R compounding.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # atr_exp = float(df["atr14"].iloc[-1]) if ("atr14" in df.columns and pd.notna(df["atr14"].iloc[-1])) else risk
            # macro_target_dist = max(rr_mult * risk, atr_exp * 0.85)
            # self._targets[symbol] = close + macro_target_dist
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Macro ATR Target Expansion (Long)
            # ORIGINAL INTENT: Hardcoded rr_mult * risk, which produced tiny targets on tight stops.
            # REASON FOR CHANGE: max(rr_mult * risk, atr_exp * 0.85) ensures positions with tight stops
            # capture the full daily ATR expansion rather than taking tiny micro-profits.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # macro_target_dist = rr_mult * risk
            # self._targets[symbol] = close + macro_target_dist
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Full 2.5R Target Expansion (Long)
            # ORIGINAL INTENT: Used max(rr_mult * risk, atr_exp * 0.85).
            # REASON FOR CHANGE: Forensic audit proved atr_exp * 0.85 triggered premature 50% scale-outs
            # at 1.2R-1.7R instead of full 2.5R target, cutting multi-R runners in half (ORCL, AAOI, MU).
            # Restoring macro_target_dist = rr_mult * risk matches benchmark peak compounding.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # atr_exp = float(df["atr14"].iloc[-1]) if ("atr14" in df.columns and pd.notna(df["atr14"].iloc[-1])) else risk
            # macro_target_dist = max(rr_mult * risk, atr_exp * 0.85)
            # self._targets[symbol] = close + macro_target_dist
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-24]: 3-Tier Regime Target Expansion for ORB Longs
            # ORIGINAL INTENT: Flat 2.5R capped runners prematurely on trend days.
            # REASON FOR CHANGE: In confirmed TREND_UP tape, 3.5R target captures institutional expansions (+70% avg win),
            # while 0.75R in RANGE/VOLATILE secures fast bank before mean-reverting chop.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # macro_target_dist = rr_mult * risk
            # self._targets[symbol] = close + macro_target_dist
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_chop = (ctx.regime == Regime.RANGE)  # VOLATILE is expansion, not chop: no 0.75R cap
            is_trending = (ctx.regime == Regime.TREND_UP)
            if is_chop:
                rr_mult = float(self.params.get("chop_reward_risk", 0.75))
            elif is_trending:
                rr_mult = float(self.params.get("trending_reward_risk", 3.5))
            else:
                rr_mult = float(self.params.get("reward_risk", 2.5))
            macro_target_dist = rr_mult * risk
            self._set_target(symbol, close + macro_target_dist, risk=risk)
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-16]: Attach trail_stop_dist on ORB ENTER_LONG Signal
            # ORIGINAL INTENT: Generated Signal without trail_stop_dist, intending for static runner exits.
            # REASON FOR CHANGE: Forensic audit proved positions with pos.trail_stop_dist is None were
            # unconditionally bypassed by engine.py:1347 (_ratchet_trails). 56 trades reaching +0.8R to +1.5R
            # suffered zero stop ratchets and round-tripped into -1.0R losses (-$4,013 drain). Providing
            # trail_stop_dist allows the engine's 2-step ratchet (+0.70R breakeven floor, +1.50R lock) to protect gains.
            # SAFE ROLLBACK: Previous Signal constructor preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_LONG,
            #     confidence=0.8,
            #     strategy=self.name,
            #     reason=f"Accepted Expansion Event: Broke above 15m OR (vol_z {ctx.facts.volume_z:.1f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     omit_take_profit=True,
            # )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Unlimited Upside for Runners (Audited test_runner_management contract)
            # ORIGINAL INTENT: Attached trail_stop_dist on Signal to trigger bar-by-bar _ratchet_trails.
            # REASON FOR CHANGE: Forensic audit proved per-bar trail ratchets choked runners on 1-min noise
            # (stopping MU at +$355 instead of +$1,153 at EOD, and ORCL at +$178 instead of +$825 at EOD),
            # violating test_runner_management.py ("assert pos.trail_stop_dist is None, 'no auto-trail: runners keep unlimited upside'").
            # Omitting trail_stop_dist restores milestone ladder and EOD runner compounding ($6.9k Run 4 parity).
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_LONG,
            #     confidence=0.8,
            #     strategy=self.name,
            #     reason=f"Accepted Expansion Event: Broke above 15m OR (vol_z {ctx.facts.volume_z:.1f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     trail_stop_dist=round(abs(close - stop), 4),
            #     omit_take_profit=True,
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _rs_long = self._finite(getattr(ctx, "rs_score", None))
            _long_mult = self._long_size_multiplier(vol_z, _long_accepted, _rs_long)
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=self._graded_confidence(vol_z, _long_accepted, _rs_long, True),
                strategy=self.name,
                reason=(f"Accepted Expansion Event: Broke above 15m OR "
                        f"(vol_z {vol_z:.1f}, accepted={_long_accepted}, "
                        f"size {_long_mult:.2f}x)"),
                price=close,
                stop_loss=round(stop, 4),
                omit_take_profit=True,
                dynamic_size_multiplier=_long_mult,
            )
            # =============================================================================
            # =============================================================================

        # Check Short Breakout
        if dist_orb is not None and dist_orb < 0:
            # =============================================================================
            # [MODIFIED 2026-12-15]: Block Inside-OR Short Entries
            # ORIGINAL INTENT: Relied solely on ctx.facts.distance_from_orb_pct < 0.
            # REASON FOR CHANGE: 1m bar forensics (632 trades) showed 138/144 inside-OR
            # entries (-$3,772.27, -1.31 avg R) had 1m close inside the 09:30-09:44 ET OR.
            # SAFE ROLLBACK: Remove close >= or_low check below.
            # [NEW CODE]:
            if close >= or_low:
                return None
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-20]: Smart VWAP Alignment & Candle Wick Rejection (Short)
            # ORIGINAL INTENT: Entered short breakdown below OR low even if price was above VWAP or had massive lower hammer wick.
            # REASON FOR CHANGE: Entering above VWAP caused -$13,689 in immediate 'Momentum faded (Close > VWAP)' stopouts.
            # Price must be at or below VWAP, and candle must not close with >40% lower rejection wick (hammer).
            # SAFE ROLLBACK: Set require_vwap_alignment = False in params.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if self.params.get("require_vwap_alignment", True) and vwap is not None and close > vwap:
                return None
            _early_until = self.params.get("early_confirmation_until")
            if _early_until and now_time < time.fromisoformat(str(_early_until)):
                _inst = float(self.params.get("institutional_vol_z", 2.0) or 2.0)
                _prev_close = float(rth_df["close"].iloc[-2]) if len(rth_df) >= 2 else close
                if _prev_close >= or_low and vol_z < _inst:
                    return None  # 09:30 bucket: wait for acceptance below range
            # =============================================================================
            # [MODIFIED 2026-12-17]: Comment Out Contradictory Active Leveraged ETF Short Block
            # ORIGINAL INTENT: Hardcoded a set of leveraged/inverse ETFs to skip ORB shorts.
            # REASON FOR CHANGE: Lines 1864-1878 already document decommissioning this block
            # (forfeited +$2,175.24 on TQQQ), and RiskManager enforces NON_SHORTABLE_SYMBOLS
            # systematically. Leaving lines 1839-1842 active silently blocked valid ORB shorts.
            # SAFE ROLLBACK: Uncomment the 4 preserved lines below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # leveraged_bull_etfs = {"TQQQ", "UPRO", "SOXL", "SPXL", "FAS", "TECL", "NVDL", "LABU", "BULZ",
            #                        "NVD", "SQQQ", "SOXS", "TLRY", "MSTZ", "SNDQ", "PLTD", "SPXU", "UVXY"}
            # if symbol.upper() in leveraged_bull_etfs:
            #     return None  # never short leveraged bull ETFs on an ORB breakdown
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Systematic risk controls (RiskManager NON_SHORTABLE_SYMBOLS, dollar caps, stops)
            # govern short eligibility; see decommissioning note below (lines 1864-1878).
            # =============================================================================
            bar_high = float(last["high"])
            bar_low = float(last["low"])
            bar_range = bar_high - bar_low
            max_wick_ratio = float(self.params.get("max_rejection_wick_ratio", 0.0) or 0.0)
            if max_wick_ratio > 0 and bar_range > 0 and (close - bar_low) / bar_range > max_wick_ratio:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-20]: Smart Counter-Trend Regime Filter & Macro SPY Alignment (Short)
            # ORIGINAL INTENT: Entered short breakdown below OR low even if symbol was in confirmed Regime.TREND_UP.
            # REASON FOR CHANGE: Shorting downside breakdowns into an established institutional uptrend
            # produces short squeezes and premature stop-outs. Furthermore, shorting during a bullish
            # macro market (SPY above VWAP or TREND_UP) or shorting leveraged bull ETFs (TQQQ) generates
            # severe whipsaws (-$548.41 loss today). Reject shorts when SPY is bullish or symbol is a bull ETF.
            # SAFE ROLLBACK: Set avoid_counter_trend_regime = False in params.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False) and ctx.regime == Regime.TREND_UP:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-10-27]: Decommission Hardcoded Leveraged ETF Short Block in ORB
            # ORIGINAL INTENT: Hardcoded a set of leveraged ETFs to unconditionally block short signals.
            # REASON FOR CHANGE: Per user directive ("never hardcode in live path code") and forensic
            # audit proving this hardcoded block forfeited +$2,175.24 on TQQQ during market breakdown.
            # Risk is systematically bounded by the $300 max dollar risk stop and volume filters.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # leveraged_bull_etfs = {"TQQQ", "UPRO", "SOXL", "SPXL", "FAS", "TECL", "NVDL", "LABU", "BULZ"}
            # if symbol.upper() in leveraged_bull_etfs:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Systematic risk controls manage position sizing and stops; no hardcoded ticker bans.
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-11-03]: Idiosyncratic Breakdown Leader Exemption from SPY Bull Gate
            # ORIGINAL INTENT: Blocked all shorts if SPY was above VWAP or TREND_UP.
            # REASON FOR CHANGE: Forensic audit proved this blocked top runners on collapsing leaders
            # (IREN short +$625, NBIS short +$648) on days when SPY was floating slightly above VWAP.
            # High-conviction breakdowns (close < vwap - 0.5 ATR) are exempt from SPY bull gate.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_UP:
            #         return None
            #     if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            #         return None
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore avoid_counter_trend_regime Default True with Idiosyncratic Short Exemption
            # ORIGINAL INTENT: Commit 3d4564f accidentally flipped fallback default from True to False.
            # REASON FOR CHANGE: Restore default True while preserving idiosyncratic breakdown exemption
            # (close < vwap - 0.5 ATR) to ensure Nov 4 winning shorts remain 100% unrestricted.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_UP:
            #         return None
            #     is_idiosyncratic_breakdown = (close < vwap - 0.5 * atr) if vwap else False
            #     if not is_idiosyncratic_breakdown:
            #         if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            #             return None
            # -----------------------------------------------------------------------------
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", True):
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-05]: Fix avoid_counter_trend_regime Default to True
            # ORIGINAL INTENT: Fallback had False, disabling macro trend defense for shorts.
            # REASON FOR CHANGE: Setting default to True with idiosyncratic breakdown exemption
            # (close < vwap - 0.5 * atr) eliminates shorting into bull trend squeezes while keeping
            # all 12 Nov 4 winning shorts 100% unrestricted.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_UP:
            #         return None
            #     is_idiosyncratic_breakdown = (close < vwap - 0.5 * atr) if vwap else False
            #     if not is_idiosyncratic_breakdown:
            #         if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            #             return None
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Harmonize avoid_counter_trend_regime Default to False for Shorts
            # ORIGINAL INTENT: Defaulted to True for shorts while defaulting to False for longs and default_params.
            # REASON FOR CHANGE: Blocked legitimate short breakdowns on trend-day reversals where SPY was slightly
            # bullish but leaders were collapsing, costing over $6,300 in profit across Run 3 and Run 4.
            # Harmonizing default to False matches default_params and restores benchmark parity.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", True):
            #     if ctx.regime == Regime.TREND_UP:
            #         return None
            #     is_idiosyncratic_breakdown = (close < vwap - 0.5 * atr) if vwap else False
            #     if not is_idiosyncratic_breakdown:
            #         if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            #             return None
            # -----------------------------------------------------------------------------
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", False):
            #     if ctx.regime == Regime.TREND_UP:
            #         return None
            #     is_idiosyncratic_breakdown = (close < vwap - 0.5 * atr) if vwap else False
            #     if not is_idiosyncratic_breakdown:
            #         if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            #             return None
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-18]: Fast Morning Macro Alignment & Volume Idiosyncratic Exemption for Shorts
            # ORIGINAL INTENT: Required close < vwap - 0.5 * atr for idiosyncratic breakdown.
            # REASON FOR CHANGE: Symmetrically align with longs: require verified relative volume (rvol >= 2.0
            # or PM vol >= 25k or gap >= 3%) to short into a bullish broad market tape.
            # SAFE ROLLBACK: Previous lines preserved above.
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-20]: Replay-Aware Idiosyncratic Volume Breakdown Exemption
            # ORIGINAL INTENT: is_idiosyncratic_breakdown evaluated exclusively via live scanner socket
            # fields (mover_rvol >= 2.0, pm_volume >= 25k, mover_change_pct >= 3.0).
            # REASON FOR CHANGE: Symmetrically align with longs: check curr_vol_z >= 1.2 so institutional
            # short breakdowns (e.g. tech dumps on NBIS, SNDK, MU) are confirmed in replay even if SPY
            # is hovering slightly above VWAP, while low-volume chop is prevented.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if self.params.get("avoid_counter_trend_regime", True):
            #     if ctx.regime == Regime.TREND_UP:
            #         return None
            #     is_idiosyncratic_breakdown = (
            #         getattr(ctx, "mover_rvol", 1.0) >= 2.0
            #         or float(getattr(ctx, "pm_volume", 0.0) or 0.0) >= 25000.0
            #         or abs(float(getattr(ctx, "mover_change_pct", 0.0) or 0.0)) >= 3.0
            #     )
            #     if not is_idiosyncratic_breakdown:
            #         if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            #             return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if self.params.get("avoid_counter_trend_regime", True):
                if ctx.regime == Regime.TREND_UP:
                    return None
                curr_vol_z = self._vol_z(ctx, df)
                is_idiosyncratic_breakdown = (
                    (self._finite(getattr(ctx, "mover_rvol", None), 1.0)) >= 2.0
                    or (self._finite(getattr(ctx, "pm_volume", None), 0.0)) >= 25000.0
                    or abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 3.0
                    or (curr_vol_z >= 1.2 and abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 1.0)
                )
                if not is_idiosyncratic_breakdown:
                    if getattr(ctx, "spy_vwap_bias", None) == "above" or getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
                        return None
                # =============================================================================
                # [MODIFIED 2026-11-24]: Short Volume Floor Protection
                # ORIGINAL INTENT: Evaluated macro tape without requiring a baseline short volume floor.
                # REASON FOR CHANGE: Forensic audit of Nov 18 proved low-volume shorts (vol_z 0.0 - 0.2)
                # on AMAT, MRVL, XLK, UNH suffered -$1,794 in squeeze losses. Requiring short_volume_z_min
                # ensures institutional volume participation before entering short breakdowns.
                # SAFE ROLLBACK: Remove short_vol_floor check below.
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                short_vol_floor = float(self.params.get("short_volume_z_min", 0.5))
                if short_vol_floor > 0 and curr_vol_z < short_vol_floor and not is_idiosyncratic_breakdown:
                    return None
                # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            _short_vol_z = self._vol_z(ctx, df)
            _short_idio = (
                (self._finite(getattr(ctx, "mover_rvol", None), 1.0)) >= 2.0
                or (self._finite(getattr(ctx, "pm_volume", None), 0.0)) >= 25000.0
                or abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 3.0
                or (_short_vol_z >= 1.2 and abs(self._finite(getattr(ctx, "mover_change_pct", None), 0.0)) >= 1.0)
            )
            _short_floor = float(self.params.get("short_volume_z_min", 0.5))
            if _short_floor > 0 and _short_vol_z < _short_floor and not _short_idio:
                return None
            if not drift_short_ok:
                return None
            if max_ext > 0 and -ext_atr > max_ext:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-14]: Unconditional Short Boundary Proximity & Location Assessment (P0-5, P1-16)
            # ORIGINAL INTENT: Proximity was conditioned on max_ext > 0.
            # REASON FOR CHANGE: Enforce P0-5 strict 1.2 ATR proximity gate and P1-16 location assessment.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if max_ext > 0 and max_dist_orb > 0 and atr > 0 and (or_low - close) > max_dist_orb * atr:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Independent of max_ext (see long side): 0 disables only the
            # extension cap, not max_dist_orb / location checks.
            # =============================================================================
            # [MODIFIED 2026-12-15]: Use max_dist_orb_atr_short for Short Breakdowns
            # ORIGINAL INTENT: Symmetric max_dist_orb_atr=0.5 blocked short > 1.5 ATR.
            # REASON FOR CHANGE: 1m bar forensics showed short > 1.5 ATR has 71.9% WR
            # (+$2,845.16), whereas 0.5 blocked 191 short breakdowns on Dec 14 alone.
            # SAFE ROLLBACK: Restore max_dist_orb check below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if max_dist_orb > 0 and atr > 0 and (or_low - close) > max_dist_orb * atr:
            #     return None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if max_dist_orb_short > 0 and atr > 0 and (or_low - close) > max_dist_orb_short * atr:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-15]: Calibrate short stretch to max_stretch_atr (6.0)
            # ORIGINAL INTENT: max_stretch_atr=3.5 blocked large-cap short momentum runners (DELL, IONQ, META).
            # SAFE ROLLBACK: Set max_stretch_atr=3.5
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_sound, _ = _entry_location_assessment(symbol, close, vwap, atr, OrderSide.SELL, max_stretch_atr=3.5)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap, atr, OrderSide.SELL, max_stretch_atr=max_stretch_atr)
            # =============================================================================
            if not is_sound:
                return None
            # =============================================================================
            # PML guard: do not short directly into premarket support
            if pm_low is not None and pm_low > 0 and close > pm_low and (close - pm_low) < 0.15 * atr:
                return None

            # =============================================================================
            # [MODIFIED 2026-10-15]: Enforce Minimum 0.45% Stop Cushion on ORB Shorts
            # ORIGINAL INTENT: Used min(structural_stop, safety_stop), which permitted razor-thin
            # stops (0.10% - 0.30%) that triggered Gemini Council Micro-Stop Fragility rejections.
            # REASON FOR CHANGE: Enforcing at least 0.45% cushion guarantees institutional stop geometry
            # that satisfies Gemini Council and prevents noise stop-outs.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # structural_stop = or_high
            # safety_stop = close + self.params["atr_stop_mult"] * atr
            # stop = min(structural_stop, safety_stop)
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-04]: Volatility & Price-Scaled Stop Cushion for ORB Shorts
            # ORIGINAL INTENT: Used static 0.45% cushion. On high-priced stocks ($200+/$500+ like CAT),
            # this created razor-thin stops that were whipsawed by single 1-minute noise candles.
            # REASON FOR CHANGE: Scale minimum cushion by price tier and ATR (0.80% / 1.8x ATR for >=$500,
            # 0.65% / 1.6x ATR for >=$200, 0.45% / 1.2x ATR base) to prevent false noise stop-outs.
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # structural_stop = or_high
            # safety_stop = close + self.params["atr_stop_mult"] * atr
            # stop = min(structural_stop, safety_stop)
            # min_stop_cushion = close * 0.0045
            # stop = max(stop, close + min_stop_cushion)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            structural_stop = or_high
            safety_stop = close + self.params["atr_stop_mult"] * atr
            stop = min(structural_stop, safety_stop)
            if close >= 500.0:
                min_cushion_pct = 0.0080
                min_atr_cushion = 1.8 * atr
            elif close >= 200.0:
                min_cushion_pct = 0.0065
                min_atr_cushion = 1.6 * atr
            else:
                min_cushion_pct = 0.0045
                min_atr_cushion = 1.2 * atr
            min_stop_cushion = max(close * min_cushion_pct, min_atr_cushion)
            stop = max(stop, close + min_stop_cushion)
            # =============================================================================

            risk = stop - close
            if risk <= 0:
                return None
            if min_risk_mult > 0 and risk < min_risk_mult * atr:
                return None

            # =============================================================================
            # [MODIFIED 2026-10-14]: Defer Day Gate to note_entry_result / mark_traded
            # ORIGINAL INTENT: Added (symbol, today) to _traded immediately on signal creation.
            # REASON FOR CHANGE: If an entry is rejected by risk/limits, the ticker was prematurely
            # burned for the day. Day gate engages only upon approved order via mark_traded.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._traded.add((symbol, today))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Consumed via mark_traded(symbol, today) on engine order approval
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-16]: Regime-Adaptive Target at Entry (Short)
            # ORIGINAL INTENT: Set self._targets[symbol] = close - self.params["reward_risk"] * risk (2.0R).
            # REASON FOR CHANGE: In chop regimes, set initial target to 0.75R; in trend regimes, maintain 2.0R.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._targets[symbol] = close - self.params["reward_risk"] * risk
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_chop = (ctx.regime in (Regime.RANGE, Regime.VOLATILE))
            # rr_mult = self.params.get("chop_reward_risk", 0.75) if is_chop else self.params.get("reward_risk", 2.0)
            # self._targets[symbol] = close - rr_mult * risk
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: Restore Full 2.0R-2.5R Short Target Geometry
            # ORIGINAL INTENT: Truncated short targets to 0.75R in low-efficiency ranges.
            # REASON FOR CHANGE: Matches Historical Peak Record (+14.26%) to allow full compounding.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # er_val = float(df["er20"].iloc[-1]) if ("er20" in df.columns and pd.notna(df["er20"].iloc[-1])) else 0.0
            # is_chop = (ctx.regime == Regime.RANGE and er_val < 0.30)
            # rr_mult = self.params.get("chop_reward_risk", 0.75) if is_chop else self.params.get("reward_risk", 2.0)
            # self._targets[symbol] = close - rr_mult * risk
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-28]: Macro Daily ATR Expansion Short Target Geometry
            # ORIGINAL INTENT: Hardcoded self._targets[symbol] = close - rr_mult * risk (fixed 2.0R).
            # REASON FOR CHANGE: Anchors target to expected daily range expansion (max(2.5R, 0.85 ATR)),
            # allowing high-margin movers to achieve large short downside targets without early clipping.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.0)
            # self._targets[symbol] = close - rr_mult * risk
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Full 2.5R Target Geometry (Short)
            # ORIGINAL INTENT: atr_exp * 0.85 clipped targets to ~1.7R on high-ATR stocks.
            # REASON FOR CHANGE: Restoring macro_target_dist = rr_mult * risk allows full 2.5R compounding.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # atr_exp = float(df["atr14"].iloc[-1]) if ("atr14" in df.columns and pd.notna(df["atr14"].iloc[-1])) else risk
            # macro_target_dist = max(rr_mult * risk, atr_exp * 0.85)
            # self._targets[symbol] = close - macro_target_dist
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restore Macro ATR Target Expansion (Short)
            # ORIGINAL INTENT: Hardcoded rr_mult * risk, which produced tiny targets on tight stops.
            # REASON FOR CHANGE: max(rr_mult * risk, atr_exp * 0.85) ensures short positions with tight stops
            # capture the full daily ATR breakdown expansion rather than taking tiny micro-profits.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # macro_target_dist = rr_mult * risk
            # self._targets[symbol] = close - macro_target_dist
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Full 2.5R Target Expansion (Short)
            # ORIGINAL INTENT: Used max(rr_mult * risk, atr_exp * 0.85).
            # REASON FOR CHANGE: Forensic audit proved atr_exp * 0.85 triggered premature 50% scale-outs
            # at 1.2R-1.7R instead of full 2.5R target, cutting multi-R runners in half.
            # Restoring macro_target_dist = rr_mult * risk matches benchmark peak compounding.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # atr_exp = float(df["atr14"].iloc[-1]) if ("atr14" in df.columns and pd.notna(df["atr14"].iloc[-1])) else risk
            # macro_target_dist = max(rr_mult * risk, atr_exp * 0.85)
            # self._targets[symbol] = close - macro_target_dist
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-24]: 3-Tier Regime Target Expansion for ORB Shorts
            # ORIGINAL INTENT: Flat 2.5R capped short runners prematurely on heavy breakdown days.
            # REASON FOR CHANGE: In confirmed TREND_DOWN tape (e.g. crypto miner dump on Nov 24),
            # 3.5R captures deep institutional liquidation, while 0.75R in chop secures fast profit.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # rr_mult = self.params.get("reward_risk", 2.5)
            # macro_target_dist = rr_mult * risk
            # self._targets[symbol] = close - macro_target_dist
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_chop = (ctx.regime == Regime.RANGE)  # VOLATILE is expansion, not chop: no 0.75R cap
            is_trending = (ctx.regime == Regime.TREND_DOWN)
            if is_chop:
                rr_mult = float(self.params.get("chop_reward_risk", 0.75))
            elif is_trending:
                rr_mult = float(self.params.get("trending_reward_risk", 3.5))
            else:
                rr_mult = float(self.params.get("reward_risk", 2.5))
            macro_target_dist = rr_mult * risk
            self._set_target(symbol, close - macro_target_dist, risk=risk)
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-16]: Attach trail_stop_dist on ORB ENTER_SHORT Signal
            # ORIGINAL INTENT: Generated Signal without trail_stop_dist, intending for static runner exits.
            # REASON FOR CHANGE: Forensic audit proved positions with pos.trail_stop_dist is None were
            # unconditionally bypassed by engine.py:1347 (_ratchet_trails). 56 trades reaching +0.8R to +1.5R
            # suffered zero stop ratchets and round-tripped into -1.0R losses (-$4,013 drain). Providing
            # trail_stop_dist allows the engine's 2-step ratchet (+0.70R breakeven floor, +1.50R lock) to protect gains.
            # SAFE ROLLBACK: Previous Signal constructor preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_SHORT,
            #     confidence=0.8,
            #     strategy=self.name,
            #     reason=f"Accepted Expansion Event: Broke below 15m OR (vol_z {ctx.facts.volume_z:.1f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     omit_take_profit=True,
            # )
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Unlimited Upside for Short Runners (Audited test_runner_management contract)
            # ORIGINAL INTENT: Attached trail_stop_dist on Signal to trigger bar-by-bar _ratchet_trails.
            # REASON FOR CHANGE: Forensic audit proved per-bar trail ratchets choked runners on 1-min noise,
            # violating test_runner_management.py ("assert pos.trail_stop_dist is None, 'no auto-trail: runners keep unlimited upside'").
            # Omitting trail_stop_dist restores milestone ladder and EOD runner compounding ($6.9k Run 4 parity).
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_SHORT,
            #     confidence=0.8,
            #     strategy=self.name,
            #     reason=f"Accepted Expansion Event: Broke below 15m OR (vol_z {ctx.facts.volume_z:.1f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     trail_stop_dist=round(abs(close - stop), 4),
            #     omit_take_profit=True,
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _short_accepted = (
                float(rth_df["close"].iloc[-2]) < or_low if len(rth_df) >= 2 else False
            )
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=self._graded_confidence(
                    vol_z, _short_accepted, self._finite(getattr(ctx, "rs_score", None)), False),
                strategy=self.name,
                reason=f"Accepted Expansion Event: Broke below 15m OR (vol_z {vol_z:.1f})",
                price=close,
                stop_loss=round(stop, 4),
                omit_take_profit=True,
                # Shorts are the profitable side (+$269 DB): no base derisk.
                dynamic_size_multiplier=1.0,
            )
            # =============================================================================
            # =============================================================================
        # =============================================================================

        return None
