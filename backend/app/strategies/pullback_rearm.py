# =============================================================================
# [CREATED 2026-11-19]: Pullback Rearm Continuation Strategy (Cross-Bot Parity with Alpha-Bot Master)
# ORIGINAL INTENT: Alpha-Bot Master captured massive continuation wins (e.g. NVD +$560.08)
# via PullbackRearm, an institutional second-chance continuation engine that enters high-conviction
# runners after a 3-bar digestion and EMA9 reclaim with volume.
# REASON FOR CHANGE: Port PullbackRearm into Betadesk to achieve full strategy parity with
# Alpha-Bot Master and capture multi-leg trend continuations across top market leaders and inverse ETFs.
# SAFE ROLLBACK: Remove this file or set enabled=False in active_settings.json.
# =============================================================================

from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register

logger = logging.getLogger("betadesk")


@register
class PullbackRearm(Strategy):
    name = "pullback_rearm"
    description = "Pullback re-arm continuation entry following extreme/chase exhaustion"
    enabled_by_default = False

    is_breakout = False
    is_structural_breakout = False
    is_mean_reversion = False
    skip_location_veto = True
    ml_threshold = 0.53
    evaluation_horizons = ["30m", "60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.70,
        Regime.VOLATILE: 0.85,
    }

    default_params = {
        "rearm_lookback_bars": 30,
        "rearm_vol_z_min": 1.0,
        "min_pullback_bars": 3,
        "atr_stop_mult": 2.0,
        "reward_risk": 2.0,
        "trailing_stop_atr_mult": 1.5,
        "min_minutes_since_open": 15,
        "max_entries_per_day": 1,
        "min_target_atr": 0.5,
        "enable_pullback_rearm": True,
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # Approved-entry COUNT per (symbol, day): max_entries_per_day is a
        # count cap, not a boolean. (Dead on_entry_filled removed: the
        # engine hook is note_entry_result -> mark_traded.)
        self._traded: dict[tuple[str, object], int] = {}

    def reset(self) -> None:
        self._traded.clear()

    def mark_traded(self, symbol: str, session_date: object) -> None:
        key = (symbol.upper(), session_date)
        self._traded[key] = self._traded.get(key, 0) + 1

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        symbol = symbol.upper()
        p = self.params
        import os
        if not bool(p.get("enable_pullback_rearm", True)) or os.environ.get("ENABLE_PULLBACK_REARM", "1").lower() in ("0", "false", "no"):
            return None
        if len(df) < 35:
            return None

        # Exit management handled by engine / runner trailing stop
        if ctx.position is not None:
            return None

        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_et = now_et.hour * 60 + now_et.minute
        minutes_from_open = mins_et - (9 * 60 + 30)
        if minutes_from_open < int(p.get("min_minutes_since_open", 15)):
            return None

        today_date = now_et.date()
        # Canonical relock gate (time-based re-entry unlock) plus the
        # max_entries_per_day count cap: relock governs spacing between
        # entries, the count governs how many per day (0 = unlimited).
        if not self._entry_allowed(ctx, symbol, today_date):
            return None
        _max_entries = int(p.get("max_entries_per_day", 1) or 0)
        if _max_entries > 0 and self._traded.get((symbol, today_date), 0) >= _max_entries:
            return None

        last = df.iloc[-1]
        needed = ("close", "open", "high", "low", "ema9", "ema20", "vwap", "atr14", "vol_z")
        if any(pd.isna(last.get(c)) for c in needed):
            return None

        close = float(last["close"])
        ema9 = float(last["ema9"])
        ema20 = float(last["ema20"])
        vwap = float(last["vwap"])
        atr = float(last["atr14"])
        vol_z = float(last["vol_z"])

        import math
        if not (math.isfinite(close) and math.isfinite(atr) and math.isfinite(vwap)) or atr <= 0 or vol_z < float(p.get("rearm_vol_z_min", 1.0)):
            return None

        lookback = max(1, int(p.get("rearm_lookback_bars", 30) or 30))
        recent_df = df.iloc[-lookback:]
        if len(recent_df) < 10:
            return None
        # rearm_lookback_bars defines the prior leg being pulled back from:
        # a long re-arm needs a higher high in the window (price actually
        # pulled back), a short re-arm a lower low.
        # Exclude the current bar: its own high/low would trivially satisfy
        # the pullback-from-a-leg condition.
        prior_df = recent_df.iloc[:-1] if len(recent_df) > 1 else recent_df
        lookback_high = float(prior_df["high"].max())
        lookback_low = float(prior_df["low"].min())
        pullback_bars = max(1, int(p.get("min_pullback_bars", 3) or 3))

        # ---- Long Pullback Re-Arm ----
        # 1. Macro / structural alignment: EMA20 >= (VWAP - 0.2*ATR) and close > VWAP
        long_aligned = ema20 >= (vwap - 0.2 * atr) and close > vwap
        if ctx.daily_sma20 is not None and close < ctx.daily_sma20:
            long_aligned = False

        if long_aligned and (ctx.mover_bias != "loser") and lookback_high > close:
            # 2. Reclaim: Prior bars dipped below EMA9, current bar reclaims above EMA9
            prev_bars = df.iloc[-pullback_bars - 1:-1]
            had_pullback = (prev_bars["close"] <= prev_bars["ema9"]).any() or (prev_bars["low"] <= prev_bars["ema20"]).any()
            reclaimed_ema9 = close > ema9 and df["close"].iloc[-2] <= df["ema9"].iloc[-2]

            # 3. Held structure: Low of pullback did not break below EMA20 - 1.0*ATR
            recent_low = float(prev_bars["low"].min())
            held_structure = recent_low >= (ema20 - 1.0 * atr)

            if had_pullback and reclaimed_ema9 and held_structure:
                stop = round(min(recent_low - 0.2 * atr, close - float(p.get("atr_stop_mult", 2.0)) * atr), 4)
                risk_dist = close - stop
                min_target_atr = float(p.get("min_target_atr", 0.5))
                if risk_dist >= min_target_atr * atr:
                    target = round(close + float(p.get("reward_risk", 2.0)) * risk_dist, 4)
                    confidence = min(0.85, 0.60 + 0.05 * min(vol_z, 2.0))
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.ENTER_LONG,
                        confidence=confidence,
                        strategy=self.name,
                        reason=f"Pullback re-arm: reclaimed EMA9 after {len(prev_bars)}-bar dip (vol_z {vol_z:.1f})",
                        price=close,
                        stop_loss=stop,
                        take_profit=target,
                        trail_stop_dist=round(float(p.get("trailing_stop_atr_mult", 1.5)) * atr, 4),
                    )

        # ---- Short Pullback Re-Arm ----
        # 1. Macro / structural alignment: EMA20 <= (VWAP + 0.2*ATR) and close < VWAP
        short_aligned = ema20 <= (vwap + 0.2 * atr) and close < vwap
        if ctx.daily_sma20 is not None and close > ctx.daily_sma20:
            short_aligned = False

        if short_aligned and (ctx.mover_bias != "gainer") and lookback_low < close:
            prev_bars = df.iloc[-pullback_bars - 1:-1]
            had_pullback = (prev_bars["close"] >= prev_bars["ema9"]).any() or (prev_bars["high"] >= prev_bars["ema20"]).any()
            reclaimed_ema9 = close < ema9 and df["close"].iloc[-2] >= df["ema9"].iloc[-2]

            recent_high = float(prev_bars["high"].max())
            held_structure = recent_high <= (ema20 + 1.0 * atr)

            if had_pullback and reclaimed_ema9 and held_structure:
                stop = round(max(recent_high + 0.2 * atr, close + float(p.get("atr_stop_mult", 2.0)) * atr), 4)
                risk_dist = stop - close
                min_target_atr = float(p.get("min_target_atr", 0.5))
                if risk_dist >= min_target_atr * atr:
                    target = round(close - float(p.get("reward_risk", 2.0)) * risk_dist, 4)
                    confidence = min(0.85, 0.60 + 0.05 * min(vol_z, 2.0))
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.ENTER_SHORT,
                        confidence=confidence,
                        strategy=self.name,
                        reason=f"Pullback re-arm short: rejected EMA9 after {len(prev_bars)}-bar bounce (vol_z {vol_z:.1f})",
                        price=close,
                        stop_loss=stop,
                        take_profit=target,
                        trail_stop_dist=round(float(p.get("trailing_stop_atr_mult", 1.5)) * atr, 4),
                    )

        return None
