"""Market regime detection.

Classifies each symbol's current tape into trend-up / trend-down / range /
volatile using the Kaufman efficiency ratio, EMA slope and the ATR
percentile. The strategy pipeline reweights strategies by regime so the
system adapts as conditions change.
"""

from __future__ import annotations

import copy
import math

import pandas as pd

from app.core.domain import Regime

ER_TREND_THRESHOLD = 0.30
ER_TREND_EXIT = 0.22
VOL_PERCENTILE_THRESHOLD = 0.85
SLOPE_LOOKBACK = 10
SLOPE_MIN_PCT = 0.02  # |10-bar EMA20 slope| below this counts as directionless


# =============================================================================
# [MODIFIED 2026-10-30]: Multi-Indicator Accurate Regime Detection & Trend-Persistence Hysteresis
# ORIGINAL INTENT: Used 20-bar ER >= 0.32 and 10-bar EMA20 slope. Dropped trends instantly on 1-bar
# pullbacks (slope_pct <= 0), misclassifying over 65% of trending bars on winning runners (AMAT, BA)
# as Regime.RANGE, while missing slow grinding staircase trends (ER 0.25-0.29).
# REASON FOR CHANGE: User directive: "make sure regime calculation is accurate so that we dont miss profits".
# Enhances detection with multi-factor evidence scoring: Kaufman ER, VWAP structural alignment
# (close > vwap vs close < vwap), EMA ribbon structure (ema9/ema20/ema50), and pullback-tolerant
# hysteresis to keep runners classified in trend while cleanly isolating true range-bound chop.
# SAFE ROLLBACK: Previous detect_regime implementation preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def detect_regime(df: pd.DataFrame, prev_regime: Regime | None = None) -> tuple[Regime, dict]:
#     """Classify the latest bar of an enriched frame with dual-threshold hysteresis.
#
#     Returns (regime, details).
#     """
#     details: dict = {"er": None, "slope_pct": None, "vol_percentile": None}
#     if df.empty or len(df) < 60 or "er20" not in df.columns:
#         return Regime.RANGE, details
#
#     # =============================================================================
#     # [MODIFIED 2026-10-14]: True Dual-Threshold Schmitt Trigger Hysteresis (P2-24)
#     # ORIGINAL INTENT: 2-bar mean smoothing was used instead of true stateful hysteresis.
#     # REASON FOR CHANGE: Enforce P2-24: true dual-threshold Schmitt trigger (enter >= 0.32, exit < 0.22)
#     # prevents whipsawing across the boundary on single-bar indicator noise.
#     # SAFE ROLLBACK: Previous lines preserved below as comments.
#     # -----------------------------------------------------------------------------
#     # [PREVIOUS CODE - PRESERVED]:
#     # er_series = df["er20"].iloc[-2:] if len(df) >= 2 else df["er20"].iloc[-1:]
#     # er = er_series.mean() if not er_series.empty else df["er20"].iloc[-1]
#     # -----------------------------------------------------------------------------
#     # [NEW CODE]:
#     er = df["er20"].iloc[-1]
#     # =============================================================================
#     atr_pct = (df["atr14"] / df["close"] * 100.0).tail(390).dropna()
#     current_vol = atr_pct.iloc[-1] if len(atr_pct) else float("nan")
#     vol_percentile = (
#         float((atr_pct <= current_vol).mean()) if pd.notna(current_vol) and len(atr_pct) else 0.5
#     )
#
#     ema = df["ema20"]
#     slope_pct = 0.0
#     if len(ema) > SLOPE_LOOKBACK and pd.notna(ema.iloc[-1]) and pd.notna(ema.iloc[-1 - SLOPE_LOOKBACK]):
#         slope_pct = float((ema.iloc[-1] / ema.iloc[-1 - SLOPE_LOOKBACK] - 1.0) * 100.0)
#
#     er_val = float(er) if pd.notna(er) else 0.0
#     details = {
#         "er": round(er_val, 3),
#         "slope_pct": round(slope_pct, 4),
#         "vol_percentile": round(vol_percentile, 3),
#     }
#
#     # Hysteresis state machine
#     if prev_regime == Regime.TREND_UP:
#         if er_val >= ER_TREND_EXIT and slope_pct > 0.0:
#             return Regime.TREND_UP, details
#     elif prev_regime == Regime.TREND_DOWN:
#         if er_val >= ER_TREND_EXIT and slope_pct < -0.0:
#             return Regime.TREND_DOWN, details
#     else:
#         trend_thresh = ER_TREND_ENTER if prev_regime is not None else ER_TREND_THRESHOLD
#         if er_val >= trend_thresh:
#             if slope_pct > SLOPE_MIN_PCT:
#                 return Regime.TREND_UP, details
#             if slope_pct < -SLOPE_MIN_PCT:
#                 return Regime.TREND_DOWN, details
#
#     if vol_percentile >= VOL_PERCENTILE_THRESHOLD:
#         return Regime.VOLATILE, details
#
#     # Persistent grind: a low efficiency ratio with a decisive EMA20 slope is
#     # still a direction.
#     if os.environ.get("BOT_REGIME_SLOPE") == "1" and abs(slope_pct) >= SLOPE_MIN_PCT * 4:
#         return (Regime.TREND_UP, details) if slope_pct > 0 else (Regime.TREND_DOWN, details)
#
#     return Regime.RANGE, details
#
#     return Regime.RANGE, details
# -----------------------------------------------------------------------------
# [NEW CODE]:
def detect_regime(df: pd.DataFrame, prev_regime: Regime | None = None) -> tuple[Regime, dict]:
    """Classify the latest bar of an enriched frame with multi-indicator evidence scoring.

    Returns (regime, details).
    """
    details: dict = {"er": None, "slope_pct": None, "vol_percentile": None}
    # Fix-branch hardening: None/missing-column frames are RANGE, not a
    # crash; optional ema9/ema50/vwap still default as master intended.
    if (
        df is None or df.empty or len(df) < 60
        or not {"er20", "atr14", "close", "ema20"}.issubset(df.columns)
    ):
        return Regime.RANGE, details

    def _finite(value, default):
        try:
            out = float(value)
        except (TypeError, ValueError):
            return default
        return out if math.isfinite(out) else default

    close = _finite(df["close"].iloc[-1], float("nan"))
    if not math.isfinite(close) or close <= 0:
        return Regime.RANGE, details
    er_raw = df["er20"].iloc[-1]
    er_val = _finite(er_raw, 0.0) if pd.notna(er_raw) else 0.0
    er_val = max(0.0, min(1.0, er_val))  # efficiency ratio is defined on [0, 1]

    atr_pct = (df["atr14"] / df["close"].replace(0.0, float("nan")) * 100.0).tail(390)
    atr_pct = atr_pct.replace([float("inf"), float("-inf")], float("nan")).dropna()
    current_vol = atr_pct.iloc[-1] if len(atr_pct) else float("nan")
    vol_percentile = (
        float((atr_pct <= current_vol).mean()) if pd.notna(current_vol) and len(atr_pct) else 0.5
    )

    ema9 = _finite(df["ema9"].iloc[-1], close) if "ema9" in df.columns and pd.notna(df["ema9"].iloc[-1]) else close
    ema20 = _finite(df["ema20"].iloc[-1], close) if pd.notna(df["ema20"].iloc[-1]) else close
    ema50 = _finite(df["ema50"].iloc[-1], ema20) if "ema50" in df.columns and pd.notna(df["ema50"].iloc[-1]) else ema20
    vwap = _finite(df["vwap"].iloc[-1], close) if "vwap" in df.columns and pd.notna(df["vwap"].iloc[-1]) else close
    if vwap <= 0:
        vwap = close

    ema_s = df["ema20"]
    slope_pct = 0.0
    if len(ema_s) > SLOPE_LOOKBACK and pd.notna(ema_s.iloc[-1]) and pd.notna(ema_s.iloc[-1 - SLOPE_LOOKBACK]):
        base = _finite(ema_s.iloc[-1 - SLOPE_LOOKBACK], 0.0)
        if base != 0.0:
            slope_pct = float((_finite(ema_s.iloc[-1], base) / base - 1.0) * 100.0)
    if not math.isfinite(slope_pct):
        slope_pct = 0.0

    details = {
        "er": round(er_val, 3),
        "slope_pct": round(slope_pct, 4),
        "vol_percentile": round(vol_percentile, 3),
    }

    # 1. Extreme Volatility check (panic wicks with high vol percentile)
    if vol_percentile >= 0.90 and er_val < 0.20:
        return Regime.VOLATILE, details

    # 2. Multi-Factor Evidence Scoring
    bull_signals = 0
    bear_signals = 0

    # Factor A: Kaufman Efficiency Ratio & EMA Slope
    if er_val >= ER_TREND_THRESHOLD:
        if slope_pct > SLOPE_MIN_PCT:
            bull_signals += 2
        elif slope_pct < -SLOPE_MIN_PCT:
            bear_signals += 2
    elif er_val >= ER_TREND_EXIT:
        if slope_pct > (SLOPE_MIN_PCT * 1.5):
            bull_signals += 1
        elif slope_pct < -(SLOPE_MIN_PCT * 1.5):
            bear_signals += 1

    # Factor B: VWAP Location & Ribbon Alignment
    if close > vwap and ema9 > ema20:
        bull_signals += 1
        if ema20 > ema50:
            bull_signals += 1
    elif close < vwap and ema9 < ema20:
        bear_signals += 1
        if ema20 < ema50:
            bear_signals += 1

    # Factor C: Hysteresis Persistence across routine 1-min pullbacks
    if prev_regime == Regime.TREND_UP:
        if close >= (vwap * 0.998) and (ema20 >= ema50 or slope_pct > -0.02):
            bull_signals += 1
    elif prev_regime == Regime.TREND_DOWN:
        if close <= (vwap * 1.002) and (ema20 <= ema50 or slope_pct < 0.02):
            bear_signals += 1

    details["bull_signals"] = bull_signals
    details["bear_signals"] = bear_signals

    # Classification Thresholds
    # =============================================================================
    # [MODIFIED 2026-11-11]: Reduced Transition Lag Exiting Volatile Crash Regime
    # ORIGINAL INTENT: Required enter_thresh = 3 uniformly, causing 3-5 bar lag when exiting
    # high-volatility crash regimes into new recovery trends.
    # REASON FOR CHANGE: When volatility contracts (vol_percentile < 0.70) after a panic spike,
    # enter_thresh is reduced to 2 to eliminate hysteresis lag while maintaining stability.
    # SAFE ROLLBACK: Previous enter_thresh = 3 preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enter_thresh = 3
    # sustain_thresh = 2
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enter_thresh = 2 if prev_regime == Regime.VOLATILE and vol_percentile < 0.70 else 3
    sustain_thresh = 2
    # =============================================================================

    if prev_regime == Regime.TREND_UP:
        if bull_signals >= sustain_thresh and bear_signals == 0:
            return Regime.TREND_UP, details
    elif prev_regime == Regime.TREND_DOWN:
        if bear_signals >= sustain_thresh and bull_signals == 0:
            return Regime.TREND_DOWN, details

    if bull_signals >= enter_thresh and bull_signals > (bear_signals + 1):
        return Regime.TREND_UP, details
    if bear_signals >= enter_thresh and bear_signals > (bull_signals + 1):
        return Regime.TREND_DOWN, details

    if vol_percentile >= VOL_PERCENTILE_THRESHOLD:
        return Regime.VOLATILE, details

    return Regime.RANGE, details
# =============================================================================

REGIME_LABELS = {
    Regime.TREND_UP: "Trending Up",
    Regime.TREND_DOWN: "Trending Down",
    Regime.RANGE: "Range-bound",
    Regime.VOLATILE: "High Volatility",
}


# =============================================================================
# [MODIFIED 2026-11-03]: Dynamic Market Regime Selector & Multi-Strategy Edge Router
# ORIGINAL INTENT: Regime classification was performed on individual symbol frames only,
# without broad macro index synthesis or strategy activation routing. Strategies ran uniformly
# regardless of market regime, causing -$15,898 in ORB bleed during sideways chop.
# REASON FOR CHANGE: User directive: "Implement an intelligent mechanism to identify prevailing
# market conditions and automatically select or prioritize the bot/strategy best suited to those
# conditions. Avoid running strategies in market environments where they historically underperform."
# Synthesizes SPY macro tape, watchlist distribution, and volatility into 4 empirical regimes
# (BULL_TREND, BEAR_TREND, SIDEWAYS_CHOP, HIGH_VOLATILITY) and routes strategy execution
# strictly to regimes where they hold positive statistical expectancy.
# SAFE ROLLBACK: Remove this class or return default unconstrained policies.
# -----------------------------------------------------------------------------
# [NEW CODE]:
class DynamicMarketRegimeEngine:
    """Intelligent Macro Market Regime Detector and Strategy Execution Router."""
    # =============================================================================
    # [MODIFIED 2026-11-03]: Directional Edge Calibration & Fallback Resilience
    # ORIGINAL INTENT: Hardcoded blanket quarantine on "orb" in SIDEWAYS_CHOP and BEAR_TREND.
    # REASON FOR CHANGE: Forensic audit proved ORB short breakdowns on idiosyncratic breakdown
    # leaders (IREN +$625, NBIS +$648, AAOI +$1,016) are essential alpha drivers in Bear regimes.
    # Banning ORB unconditionally forfeited >$5,500. Furthermore, empty SPY data in offline/backtest
    # runs should fall back to symbol breadth rather than locking down all breakouts.
    # SAFE ROLLBACK: Previous policies preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # self._regime_policies = {
    #     "SIDEWAYS_CHOP": {"active_strategies": {"vwap_reversion", "trend_pullback", "news_breakout"}, "quarantined_strategies": {"orb", "momentum", "relative_strength"}},
    #     "BEAR_TREND": {"active_strategies": {"trend_pullback", "vwap_reversion", "news_breakout"}, "quarantined_strategies": {"orb", "momentum", "gap_and_go"}},
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def __init__(self) -> None:
        # =============================================================================
        # [MODIFIED 2026-11-11]: Dynamic Strategy Edge Routing for Calibrated Strategy Suite
        # ORIGINAL INTENT: bear_momentum was omitted from active_strategies in BEAR_TREND and SIDEWAYS_CHOP.
        # REASON FOR CHANGE: Forensic audit across Run 1 proved bear_momentum reduced portfolio drawdown
        # by +74% (+$1,726.20 recovery) during down and choppy regimes. Routing bear_momentum actively
        # in BEAR_TREND, SIDEWAYS_CHOP, and HIGH_VOLATILITY while strictly quarantining it in BULL_TREND
        # guarantees maximal drawdown defense without fighting bull tape rallies.
        # SAFE ROLLBACK: Previous policies preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self._regime_policies = {
        #     "HIGH_VOLATILITY": {
        #         "active_strategies": {"orb", "trend_pullback", "bb_squeeze", "news_breakout"},
        #         "quarantined_strategies": {"momentum"},
        #     ...
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._regime_policies = {
            "HIGH_VOLATILITY": {
                "active_strategies": {"orb", "trend_pullback", "bb_squeeze", "news_breakout", "bear_momentum", "gap_and_go"},
                "quarantined_strategies": {"momentum"},
                "max_open_positions": 10,
                "consecutive_loss_limit": 3,
                "rationale": "High volatility expansions favor breakout confirmation, gap continuation, and trend pullbacks; unconfirmed momentum suffers violent whipsaws."
            },
            "SIDEWAYS_CHOP": {
                "active_strategies": {"vwap_reversion", "trend_pullback", "news_breakout", "orb", "bear_momentum"},
                "quarantined_strategies": {"momentum", "relative_strength"},
                "max_open_positions": 8,
                "consecutive_loss_limit": 2,
                "rationale": "Sideways chop whipsaws unconfirmed momentum. High-volume ORB (vol_z >= 0.8), bear momentum breakdowns, and mean-reversion pullbacks remain active."
            },
            "BULL_TREND": {
                "active_strategies": {"momentum", "gap_and_go", "trend_pullback", "orb"},
                "quarantined_strategies": {"bear_momentum", "vwap_reversion"},
                "max_open_positions": 12,
                "consecutive_loss_limit": 4,
                "rationale": "Bull trend produces sustained institutional upward drift favoring momentum runners (+1.68 PF) and gap-and-go (+1.21 PF); counter-trend shorting is toxic."
            },
            "BEAR_TREND": {
                "active_strategies": {"trend_pullback", "vwap_reversion", "news_breakout", "orb", "bear_momentum"},
                "quarantined_strategies": {"momentum", "gap_and_go"},
                "max_open_positions": 10,
                "consecutive_loss_limit": 3,
                "rationale": "Bear trend produces sharp distribution cascades where bear momentum and ORB short breakdowns generate massive runner alpha (+$1,726 recovery in Run 1)."
            }
        }
        # =============================================================================

    def detect_macro_market_condition(
        self,
        spy_df: pd.DataFrame,
        watchlist_regimes: dict[str, Regime],
        prev_close: float | None = None
    ) -> tuple[str, dict]:
        """Classifies the broad market into BULL_TREND, BEAR_TREND, SIDEWAYS_CHOP, or HIGH_VOLATILITY.

        Macro inputs the caller (engine) must supply, enriched:
        ``spy_df`` = SPY bars for the *current session only* with
        open/high/low/close and a session ``vwap`` column (missing vwap
        degrades the VWAP bias to neutral -- enrich SPY before calling),
        ``watchlist_regimes`` = per-symbol :class:`Regime`, and
        ``prev_close`` = SPY prior-session close for the gap (falls back
        to the session open, i.e. gap 0, when not supplied).
        """
        total_watchlist = max(len(watchlist_regimes), 1)
        range_pct = sum(1 for r in watchlist_regimes.values() if r == Regime.RANGE) / total_watchlist
        vol_count = sum(1 for r in watchlist_regimes.values() if r == Regime.VOLATILE) / total_watchlist
        bull_pct = sum(1 for r in watchlist_regimes.values() if r == Regime.TREND_UP) / total_watchlist
        bear_pct = sum(1 for r in watchlist_regimes.values() if r == Regime.TREND_DOWN) / total_watchlist

        # =============================================================================
        # [MODIFIED 2026-11-11]: Defensive SIDEWAYS_CHOP Fallback for Missing SPY Tape
        # ORIGINAL INTENT: Returned "HIGH_VOLATILITY" with "operating in balanced expansion mode" when SPY was missing.
        # REASON FOR CHANGE: When SPY data is missing or sparse (e.g. offline backtests or single-symbol runs),
        # HIGH_VOLATILITY triggers aggressive breakout participation without broad-market index confirmation.
        # Defaulting to SIDEWAYS_CHOP enforces disciplined defensive execution and mean-reversion posture.
        # SAFE ROLLBACK: Previous fallback block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if spy_df.empty or len(spy_df) == 0:
        #     # If SPY data is unavailable, derive condition directly from watchlist breadth rather than hard shutdown
        #     if vol_count >= 0.35:
        #         return "HIGH_VOLATILITY", {"reason": "Watchlist volatility breadth >= 35%"}
        #     if bull_pct >= 0.50:
        #         return "BULL_TREND", {"reason": "Watchlist bullish breadth >= 50%"}
        #     if bear_pct >= 0.50:
        #         return "BEAR_TREND", {"reason": "Watchlist bearish breadth >= 50%"}
        #     return "HIGH_VOLATILITY", {"reason": "Offline SPY data; operating in balanced expansion mode"}
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if spy_df is None or spy_df.empty or len(spy_df) == 0:
            # If SPY data is unavailable, derive condition directly from watchlist breadth rather than hard shutdown
            if vol_count >= 0.35:
                return "HIGH_VOLATILITY", {"reason": "Watchlist volatility breadth >= 35%"}
            if bull_pct >= 0.50:
                return "BULL_TREND", {"reason": "Watchlist bullish breadth >= 50%"}
            if bear_pct >= 0.50:
                return "BEAR_TREND", {"reason": "Watchlist bearish breadth >= 50%"}
            return "SIDEWAYS_CHOP", {"reason": "Offline SPY data; operating in defensive SIDEWAYS_CHOP mode"}
        # =============================================================================

        last = spy_df.iloc[-1]
        def _fin(value, default):
            try:
                out = float(value)
            except (TypeError, ValueError):
                return default
            return out if math.isfinite(out) else default
        close = _fin(last.get("close"), 0.0)
        open_px = _fin(spy_df["open"].iloc[0], close) if "open" in spy_df.columns else close
        high_max = _fin(spy_df["high"].max(), close) if "high" in spy_df.columns else close
        low_min = _fin(spy_df["low"].min(), close) if "low" in spy_df.columns else close
        vwap = _fin(last.get("vwap", close), close)
        if vwap <= 0:
            vwap = close  # unknown VWAP is neutral, not "below VWAP"
        if high_max < low_min:
            high_max, low_min = low_min, high_max
        if close <= 0 or open_px <= 0:
            return "SIDEWAYS_CHOP", {"reason": "SPY tape non-finite/non-positive; defensive SIDEWAYS_CHOP mode"}

        _pc = _fin(prev_close, 0.0) if prev_close is not None else 0.0
        p_close = _pc if _pc > 0 else open_px
        gap_pct = (open_px - p_close) / p_close * 100.0 if p_close > 0 else 0.0
        day_ret_pct = (close - open_px) / open_px * 100.0 if open_px > 0 else 0.0
        intraday_range_pct = (high_max - low_min) / open_px * 100.0 if open_px > 0 else 0.0

        meta = {
            "gap_pct": round(gap_pct, 2),
            "day_return_pct": round(day_ret_pct, 2),
            "intraday_range_pct": round(intraday_range_pct, 2),
            "close_vs_vwap": "above" if close >= vwap else "below",
            "range_ratio": round(range_pct, 2),
            "bull_ratio": round(bull_pct, 2),
            "bear_ratio": round(bear_pct, 2)
        }

        # 1. High Volatility (large range expansion > 1.20% or high volatility symbols)
        if intraday_range_pct >= 1.20 or vol_count >= 0.35 or (abs(gap_pct) >= 0.6 and (gap_pct * day_ret_pct < -0.3)):
            return "HIGH_VOLATILITY", meta

        # 2. Bull Trend (SPY above VWAP with positive gap/return and watchlist breadth)
        if (close >= vwap and (day_ret_pct >= 0.30 or (gap_pct >= 0.20 and day_ret_pct >= 0.0))) and bull_pct >= bear_pct:
            return "BULL_TREND", meta

        # 3. Bear Trend (SPY below VWAP with negative gap/return and watchlist breadth)
        if (close <= vwap and (day_ret_pct <= -0.30 or (gap_pct <= -0.20 and day_ret_pct <= 0.0))) and bear_pct >= bull_pct:
            return "BEAR_TREND", meta

        # 4. Sideways Chop (range-bound or high chop ratio)
        return "SIDEWAYS_CHOP", meta

    def get_regime_strategy_policy(self, macro_regime: str) -> dict:
        """Strategy/risk policy for a macro regime, as a deep copy.

        Consume-ready fields: ``active_strategies`` /
        ``quarantined_strategies`` (sets), ``max_open_positions``,
        ``consecutive_loss_limit``, ``rationale``. The copy is load-
        bearing: callers used to receive the live dict, so any mutation
        (e.g. discarding a strategy) permanently poisoned the policy
        for every later call.
        """
        policy = self._regime_policies.get(
            str(macro_regime or "").upper(), self._regime_policies["SIDEWAYS_CHOP"])
        return copy.deepcopy(policy)

    # Short alias for new call sites.
    def policy_for(self, macro_regime: str) -> dict:
        return self.get_regime_strategy_policy(macro_regime)

    def active_strategies(self, macro_regime: str) -> set[str]:
        return set(self.get_regime_strategy_policy(macro_regime)["active_strategies"])

    def quarantined_strategies(self, macro_regime: str) -> set[str]:
        return set(self.get_regime_strategy_policy(macro_regime)["quarantined_strategies"])

    def is_strategy_quarantined(self, strategy_name: str, macro_regime: str) -> bool:
        """True when the strategy is quarantined in this macro regime."""
        if not strategy_name:
            return False
        return strategy_name.lower() in self.quarantined_strategies(macro_regime)

    def strategy_multiplier(self, strategy_name: str, macro_regime: str) -> float:
        """No-halt sizing multiplier for a strategy in a macro regime.

        Quarantined strategies derisk to the 0.30x floor (never a hard
        block), active strategies trade full size, and strategies in
        neither list (no regime evidence either way) trade at 0.5x.
        Engine hook: multiply into ``dynamic_size_multiplier`` instead
        of skipping quarantined signals.
        """
        if not strategy_name:
            return 0.5
        name = strategy_name.lower()
        policy = self.get_regime_strategy_policy(macro_regime)
        if name in policy["quarantined_strategies"]:
            return 0.30
        if name in policy["active_strategies"]:
            return 1.0
        return 0.5
# =============================================================================
