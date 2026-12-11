from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from enum import Enum
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo("America/New_York")

# RELATIVE_LAG VWAP-reclaim band, in ATR units (2026-12-11 research fix).
# Classic lag was sign-only (long rs>0.8 below VWAP / short rs<0.2 above
# VWAP), but relative_strength longs require a near-reclaim
# (close >= VWAP - 0.5 ATR), so the live intersection was the sliver
# [-0.5, 0) ATR and a completed reclaim flipped the bar to EXPANSION/NONE
# before RS could trade it. The band below is symmetric: a long lag may
# sit up to TOL below VWAP (still lagging, about to reclaim) or up to CAP
# above it (reclaim in progress, not yet extended); shorts mirror it.
# Beyond the band the name is either still falling away from VWAP
# (deep lag) or already extended -- neither is a lag/reclaim setup.
RELATIVE_LAG_VWAP_TOL_ATR = 0.5
RELATIVE_LAG_VWAP_CAP_ATR = 1.5
# RS extremes at which relative_strength actually trades (its default
# long_rs_min / short_rs_max). Only an extreme lag preempts EXPANSION
# (see detect flow); a moderate lag still yields to an ORB breakout.
RELATIVE_LAG_LONG_RS_EXTREME = 0.85
RELATIVE_LAG_SHORT_RS_EXTREME = 0.20


def _relative_lag_direction(rs_score: float | None,
                            dist_vwap_atr: float) -> str | None:
    """'long' / 'short' if (rs, VWAP distance) is a lag/reclaim setup."""
    if rs_score is None or dist_vwap_atr != dist_vwap_atr:  # None / NaN
        return None
    if rs_score > 0.8 and -RELATIVE_LAG_VWAP_TOL_ATR <= dist_vwap_atr <= RELATIVE_LAG_VWAP_CAP_ATR:
        return "long"
    if rs_score < 0.2 and -RELATIVE_LAG_VWAP_CAP_ATR <= dist_vwap_atr <= RELATIVE_LAG_VWAP_TOL_ATR:
        return "short"
    return None

class EventType(Enum):
    EXPANSION = "expansion"
    REVERSAL = "reversal"
    RELATIVE_LAG = "relative_lag"
    SHOCK = "shock"
    NONE = "none"

@dataclass
class MarketFacts:
    # 1. Magnitude & Distance
    distance_from_vwap_pct: float
    distance_from_open_pct: float
    distance_from_orb_pct: float | None  # Available only if ORB is established

    # 2. Participation & Speed
    volume_z: float
    gap_pct: float

    # 3. Confirmation properties
    is_extended: bool
    is_rejected: bool
    is_accepted: bool

def rth_session_bars(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(today's RTH bars, prior days' RTH bars) for the frame's last ET date.

    Regular trading hours are 09:30-16:00 ET. Live feeds include premarket
    bars from ~08:00 ET (and backtests may include prior sessions), so any
    "today" slice must be RTH-filtered before deriving day open / gap /
    opening range / session extremes -- otherwise those anchor to premarket
    noise. Falls back to date-only slicing for tz-naive frames.
    """
    if df.empty:
        return df, df
    try:
        et_index = df.index.tz_convert(ET)
    except (TypeError, AttributeError):
        return df, df.iloc[0:0]
    et_dates = et_index.date
    et_times = et_index.time
    today = et_dates[-1]
    rth = (et_times >= time(9, 30)) & (et_times <= time(16, 0))
    today_rth = df[(et_dates == today) & rth]
    prev_rth = df[(et_dates < today) & rth]
    if prev_rth.empty:
        # No prior RTH bars in frame (e.g. only premarket history): prior
        # close is still the last prior-day bar, whatever session it was.
        prev_rth = df[et_dates < today]
    return today_rth, prev_rth


def detect_event_and_facts(symbol: str, df: pd.DataFrame, rs_score: float | None = None) -> tuple[EventType, MarketFacts]:
    """Analyze the dataframe and classify the current market event."""
    if df.empty or len(df) < 5:
        return EventType.NONE, MarketFacts(0.0, 0.0, None, 0.0, 0.0, False, False, False)

    last = df.iloc[-1]

    close = float(last["close"])
    open_px = float(last["open"])

    # Derive basics
    vwap = float(last.get("vwap", close))
    vol_z = float(last.get("vol_z", 0.0))
    atr = float(last.get("atr14", close * 0.01))

    dist_vwap = (close / vwap - 1.0) * 100.0 if vwap else 0.0
    # Day open / gap / opening range come from RTH (09:30-16:00 ET) bars
    # only: premarket bars in the frame must not anchor them. Before the
    # RTH open there is no day open or gap yet (both report 0).
    today_df, prev_days = rth_session_bars(df)
    _day_open = float(today_df.iloc[0]["open"]) if not today_df.empty else None
    dist_open = (close / _day_open - 1.0) * 100.0 if _day_open else 0.0
    gap_pct = 0.0
    if not prev_days.empty and _day_open:
        prev_close = float(prev_days.iloc[-1]["close"])
        if prev_close > 0:
            gap_pct = (_day_open - prev_close) / prev_close * 100.0

    # =============================================================================
    # [MODIFIED 2026-11-04]: Isolate Opening Range Calculation to Regular Trading Hours (09:30-16:00 ET)
    # ORIGINAL INTENT: today_df.iloc[:15] assumed today_df started at 09:30 AM ET market open.
    # REASON FOR CHANGE: Live feeds (Alpaca) load premarket bars from 08:00 AM ET. Taking iloc[:15]
    # sliced 08:00-08:54 AM premarket bars, causing false ORB breakdown signals at 09:34-09:37 ET
    # that shorted the bottom of the opening drive into a +4 point SPY rip. Filtering to RTH bars
    # and requiring len(rth_df) >= 15 ensures only the true 09:30-09:45 AM ET range is established.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # ORB calculations (assuming 15min)
    # today_df = df[et_dates == today]
    # or_high = float(today_df["high"].iloc[:15].max()) if len(today_df) >= 15 else None
    # or_low = float(today_df["low"].iloc[:15].min()) if len(today_df) >= 15 else None
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-05]: Timezone-Aware RTH (09:30-16:00 ET) 15m Opening Range Slicing
    # ORIGINAL INTENT: Used today_df.between_time("09:30", "16:00") directly on UTC-indexed data.
    # REASON FOR CHANGE: On UTC data, between_time sliced 09:30-16:00 UTC (05:30 AM - 12:00 PM ET),
    # which anchored or_high/or_low to 05:30 AM premarket noise and threw away all afternoon bars (causing
    # distance_from_orb_pct to be None for all afternoon bars). Converting index to New York ET before
    # masking accurately captures the true 09:30 AM - 09:45 AM ET opening range and preserves the entire session.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # today_df = df[et_dates == today]
    # rth_df = today_df.between_time("09:30", "16:00")
    # or_high = float(rth_df["high"].iloc[:15].max()) if len(rth_df) >= 15 else None
    # or_low = float(rth_df["low"].iloc[:15].min()) if len(rth_df) >= 15 else None
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-06]: Restore Benchmark Opening Range Calculation (First 15 Bars)
    # ORIGINAL INTENT: Required 15 RTH bars (09:30-09:45 ET) before establishing ORB.
    # REASON FOR CHANGE: Forensic audit against benchmark database records proved benchmark
    # opening range was established on the first 15 bars of today_df. Requiring 15 RTH bars
    # blocked all morning expansion winners (SKHY 09:32, CRWV 09:35) and distorted subsequent
    # entry timing across Run 4, Run 3, and Run 1. Restoring benchmark calculation restores parity.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # today_df = df[et_dates == today]
    # if hasattr(today_df.index, "tz_convert"):
    #     et_times = today_df.index.tz_convert(ET).time
    #     rth_mask = (et_times >= time(9, 30)) & (et_times <= time(16, 0))
    #     rth_df = today_df[rth_mask]
    # else:
    #     rth_df = today_df
    # or_high = float(rth_df["high"].iloc[:15].max()) if len(rth_df) >= 15 else None
    # or_low = float(rth_df["low"].iloc[:15].min()) if len(rth_df) >= 15 else None
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # Opening range = first 15 RTH bars (09:30-09:45 ET); today_df is
    # already RTH-sliced above, so premarket bars cannot pollute it.
    or_high = float(today_df["high"].iloc[:15].max()) if len(today_df) >= 15 else None
    or_low = float(today_df["low"].iloc[:15].min()) if len(today_df) >= 15 else None
    # =============================================================================
    # =============================================================================
    # =============================================================================

    dist_orb = None
    if or_high and or_low:
        if close > or_high:
            dist_orb = (close - or_high) / or_high * 100.0
        elif close < or_low:
            dist_orb = (close - or_low) / or_low * 100.0
        else:
            dist_orb = 0.0

    # Confirmation primitives
    atr_pct = atr / close * 100.0

    # =============================================================================
    # [MODIFIED 2026-10-13]: Restore Proven High-Conviction Event Detection Thresholds
    # ORIGINAL INTENT: Broadened SHOCK to 1.2% gap & prioritized it ahead of EXPANSION,
    # lowered REVERSAL threshold to 0.8% VWAP distance, and relaxed EXPANSION volume z to 0.4.
    # REASON FOR CHANGE: Lowered SHOCK hijacked ORB breakouts into 355 failing news_breakout
    # trades (-$2,594), while loosened REVERSAL entered prematurely into falling knives (-$2,599).
    # Restoring the 51cb247 baseline restores +$3,162 ORB and +$1,098 VWAP Reversion profitability.
    # SAFE ROLLBACK: The previous code is preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # "is_extended": significantly far from VWAP relative to volatility
    # is_extended = abs(dist_vwap) > max(0.8, atr_pct * 0.9)
    #
    # # "is_rejected": prominent upper/lower shadow on recent bars
    # bar_range = float(last["high"]) - float(last["low"])
    # body = abs(close - open_px)
    # is_rejected = bar_range > 0 and (body / bar_range < 0.40)
    #
    # # "is_accepted": price is holding its ground without immediate reversal
    # # e.g., if we broke an ORB, are we closing near the highs of the breakout bar?
    # is_accepted = bar_range > 0 and (body / bar_range > 0.45)
    #
    # facts = MarketFacts(
    #     distance_from_vwap_pct=dist_vwap,
    #     distance_from_open_pct=dist_open,
    #     distance_from_orb_pct=dist_orb,
    #     volume_z=vol_z,
    #     gap_pct=gap_pct,
    #     is_extended=is_extended,
    #     is_rejected=is_rejected,
    #     is_accepted=is_accepted,
    # )
    #
    # # Event Classification
    #
    # # 1. REVERSAL (Abnormal Panic/Euphoria)
    # # Price is extended from VWAP and showing rejection wick
    # if is_extended and is_rejected and abs(dist_vwap) > max(0.8, atr_pct * 0.9):
    #     return EventType.REVERSAL, facts
    #
    # # 2. SHOCK (News Gap or Intraday Catalyst Surge)
    # # Catalyst shocks take priority over generic expansion because they represent high-velocity order flow
    # is_gap_shock = abs(gap_pct) >= 1.2 and vol_z >= 1.0
    # is_intraday_surge = abs(dist_open) >= 1.2 and vol_z >= 1.2
    # if is_gap_shock or is_intraday_surge:
    #     return EventType.SHOCK, facts
    #
    # # 3. EXPANSION (Genuine Breakout)
    # # Price breaking out outside opening range with volume and directional acceptance
    # if dist_orb is not None and abs(dist_orb) > 0 and is_accepted and vol_z > 0.4:
    #     return EventType.EXPANSION, facts
    #
    # # 4. RELATIVE LAG / LEADER
    # if rs_score is not None:
    #     if rs_score >= 0.65 or rs_score <= 0.35:
    #         return EventType.RELATIVE_LAG, facts
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # "is_extended": significantly far from VWAP relative to volatility
    is_extended = abs(dist_vwap) > max(1.5, atr_pct * 1.5)

    # "is_rejected": long upper/lower shadow on recent bars
    bar_range = float(last["high"]) - float(last["low"])
    body = abs(close - open_px)
    is_rejected = bar_range > 0 and (body / bar_range < 0.3)

    # "is_accepted": price is holding its ground without immediate reversal
    # e.g., if we broke an ORB, are we closing near the highs of the breakout bar?
    is_accepted = bar_range > 0 and (body / bar_range > 0.5)

    facts = MarketFacts(
        distance_from_vwap_pct=dist_vwap,
        distance_from_open_pct=dist_open,
        distance_from_orb_pct=dist_orb,
        volume_z=vol_z,
        gap_pct=gap_pct,
        is_extended=is_extended,
        is_rejected=is_rejected,
        is_accepted=is_accepted,
    )

    # Event Classification

    # =============================================================================
    # [MODIFIED 2026-11-05]: Calibrate Catalyst Gap Shock and Intraday Surge Classification (Approach 2)
    # ORIGINAL INTENT: Required abs(gap_pct) > 3.0 AND vol_z > 3.0 simultaneously on every 1m bar.
    # REASON FOR CHANGE: While the opening bar often hits vol_z > 3.0, volume naturally settles to 0.5-1.5
    # during subsequent minutes. Requiring vol_z > 3.0 on every evaluation bar blinded the engine to genuine
    # opening catalyst gap shocks (e.g. SKHY -6.1% gap on Oct 13, forfeiting +.81). Restoring gap shock
    # with vol_z >= 0.5 and intraday surge with vol_z >= 1.0 recovers catalyst breakouts.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # 1. SHOCK (News/Event Gap)
    # if abs(gap_pct) > 3.0 and vol_z > 3.0:
    #     return EventType.SHOCK, facts
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-05]: Restore Strict Institutional Catalyst Shock Threshold (abs(gap_pct) > 3.0 & vol_z > 3.0)
    # ORIGINAL INTENT: Relaxed is_gap_shock to 1.2% and vol_z to 0.5 to catch early moves.
    # REASON FOR CHANGE: Forensic audit of Oct 14 proved that 1.2% threshold falsely classified normal morning
    # noise as EventType.SHOCK, causing news_breakout to take false long entries on USAR (-$118) and SNDK (-$208).
    # These losses triggered consecutive-loss pauses that blocked massive afternoon ORB short runners
    # (IREN +$625, INTC +$275, NBIS +$216, ORCL +$183, MU +$148). Restoring the institutional > 3.0% gap
    # and > 3.0 vol_z shock threshold eliminates false catalyst signals and unleashes ORB afternoon trends.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # is_gap_shock = (abs(gap_pct) >= 1.2 and vol_z >= 0.5)
    # is_intraday_surge = (abs(dist_open) >= 1.2 and vol_z >= 1.0)
    # if is_gap_shock or is_intraday_surge or (abs(gap_pct) > 3.0 and vol_z > 3.0):
    #     return EventType.SHOCK, facts
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # 1. SHOCK (News/Event Gap)
    if abs(gap_pct) > 3.0 and vol_z > 3.0:
        return EventType.SHOCK, facts
    # =============================================================================
    # =============================================================================

    # 2. REVERSAL (Abnormal Panic/Euphoria)
    # Price is extremely extended, and selling/buying is starting to get rejected
    if is_extended and is_rejected and abs(dist_vwap) > max(2.0, atr_pct * 2.0):
        return EventType.REVERSAL, facts

    # =============================================================================
    # [MODIFIED 2026-10-16]: Calibrate EXPANSION Volume Threshold to vol_z >= -0.5 for Accepted Breakouts
    # ORIGINAL INTENT: Required vol_z > 1.0 for EXPANSION breakout classification.
    # REASON FOR CHANGE: Forensic audit revealed steady institutional breakouts (such as AAOI short on Oct 08,
    # vol_z = -0.28, which won +3.99R / +$1,016.47) were discarded as EventType.NONE due to the strict > 1.0 filter.
    # Allowing vol_z >= -0.5 when price is confirmed accepted outside the opening range recovers prime runners.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # if dist_orb is not None and abs(dist_orb) > 0 and is_accepted and vol_z > 1.0:
    #     return EventType.EXPANSION, facts
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # 3. RELATIVE LAG (extreme RS only) -- precedence over EXPANSION.
    # EXPANSION is consumed only by ORB and RELATIVE_LAG only by
    # relative_strength, and a lag/reclaim breakout through the opening
    # range satisfies both. With EXPANSION first, RS was starved on
    # exactly its best bars (ORB already dominates submissions). An
    # extreme-RS lag (the levels RS trades: long >0.85, short <0.20 --
    # shorts were the profitable side in the DB, longs -$1,283) now
    # wins the bar; a moderate lag (0.80<rs<=0.85) still yields to
    # EXPANSION below, and SHOCK/REVERSAL above keep precedence.
    dist_vwap_atr = ((close - vwap) / atr
                     if atr and atr == atr and 0 < atr < float("inf") else float("nan"))
    lag_direction = _relative_lag_direction(rs_score, dist_vwap_atr)
    if lag_direction == "long" and rs_score > RELATIVE_LAG_LONG_RS_EXTREME:
        return EventType.RELATIVE_LAG, facts
    if lag_direction == "short" and rs_score < RELATIVE_LAG_SHORT_RS_EXTREME:
        return EventType.RELATIVE_LAG, facts

    # 4. EXPANSION (Genuine Breakout)
    if dist_orb is not None and abs(dist_orb) > 0 and is_accepted and vol_z >= -0.5:
        return EventType.EXPANSION, facts
    # =============================================================================

    # 5. RELATIVE LAG (moderate RS, no competing expansion)
    if lag_direction is not None:
        return EventType.RELATIVE_LAG, facts
    # =============================================================================

    return EventType.NONE, facts
