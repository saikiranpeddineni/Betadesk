"""Gap & Go Strategy.

Exploits pre-market gap stocks with strong volume. Uses VWAP + EMA
confirmation and requires a bullish/bearish candle close in the
direction of the gap. Only trades during the morning drive window.

Requires `ctx.mover_change_pct` to be populated by the engine/scanner;
signals are suppressed gracefully if it is not available.
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register

ET = ZoneInfo("America/New_York")


@register
class GapAndGo(Strategy):
    name = "gap_and_go"
    description = "Pre-market catalyst continuation (Gap & Go)"

    is_breakout = True
    ml_threshold = 0.54
    evaluation_horizons = ["60m", "close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.10,
        Regime.VOLATILE: 0.80,
    }
    default_params = {
        "min_gap_pct": 2.0,     # minimum gap percentage to qualify
        "vol_z_min": 2.0,       # minimum volume Z-score for conviction (standard institutional threshold)
        "max_ext_vwap_atr": 1.5,  # anti-chase: max ATRs below VWAP on gap-DOWN shorts; 0 = off
        # Location floor for longs: gap-UP continuation requires proximity to the
        # session high. A close more than k * ATR below the high means the gap
        # already failed intraday and the entry is catching the fade, not the
        # drive (measured root cause of the 2026-08-25 MAIR-style loss).
        # 0 = off.
        "max_dist_high_atr": 0.0,
        "start_time": "09:35",  # only trade after the first 5 minutes are established
        "end_time": "11:30",    # stop trading after the morning drive
        "reward_risk": 2.5,
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty:
            return None

        et_dates = df.index.tz_convert(ET).date
        et_times = df.index.tz_convert(ET).time
        today = et_dates[-1]
        now_time = et_times[-1]

        if ctx.position is not None:
            if ctx.position.strategy == self.name:
                if now_time >= time(15, 55):
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.EXIT,
                        confidence=1.0,
                        strategy=self.name,
                        reason="End of day exit (15:55 ET)",
                        price=float(df.iloc[-1]["close"]),
                    )
            return None

        # Only trade once per symbol per day
        if not self._entry_allowed(ctx, symbol, today):
            return None

        # Time gating (morning drive only)
        p = self.params
        start_t = time.fromisoformat(p["start_time"])
        end_t = time.fromisoformat(p["end_time"])
        if not (start_t <= now_time <= end_t):
            return None

        # Requires scanner gap context â€” suppress gracefully if not available
        if not ctx.mover_change_pct:
            return None

        gap_pct = ctx.mover_change_pct
        min_gap = p["min_gap_pct"]
        reward_risk = p["reward_risk"]
        is_gap_up = gap_pct >= min_gap
        is_gap_down = gap_pct <= -min_gap

        if not (is_gap_up or is_gap_down):
            return None

        last_row = df.iloc[-1]
        for col in ("close", "open", "vwap", "ema9", "ema20", "vol_z", "atr14"):
            if col not in last_row or pd.isna(last_row[col]):
                return None

        close_px = float(last_row["close"])
        open_px = float(last_row["open"])
        vwap = float(last_row["vwap"])
        ema9 = float(last_row["ema9"])
        ema20 = float(last_row["ema20"])
        vol_z = float(last_row["vol_z"])
        atr = float(last_row["atr14"])

        if vol_z < p["vol_z_min"]:
            return None

        # Anti-chase: skip gap-DOWN shorts stretched more than k * ATR below VWAP
        # (shorting an exhausted flush). Longs uncapped -- upside grinds persist;
        # late shorts into flushes are the documented loser pattern (2026-08-24).
        max_ext = float(p.get("max_ext_vwap_atr") or 0.0)
        if max_ext > 0 and atr > 0 and is_gap_down and (vwap - close_px) / atr > max_ext:
            return None

        # Long location floor: skip gap-UP continuations priced far off the
        # session high (the drive already died; entry would be catching the fade).
        max_dist_high = float(p.get("max_dist_high_atr") or 0.0)
        if max_dist_high > 0 and atr > 0 and is_gap_up:
            today_df = df[et_dates == today]
            if len(today_df) >= 5:
                day_high = float(today_df["high"].max())
                if (day_high - close_px) / atr > max_dist_high:
                    return None

        # Confidence scales with volume and EMA spread
        ema_spread_pct = abs(ema9 - ema20) / ema20 * 100.0 if ema20 != 0 else 0.0
        confidence = min(0.90, 0.55 + (0.05 * max(0.0, vol_z)) + (0.05 * min(2.0, ema_spread_pct)))

        if is_gap_up and close_px > vwap and ema9 > ema20 and close_px > open_px:
            stop = ema20 - atr
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=round(confidence, 4),
                strategy=self.name,
                reason=f"Gap up continuation breakout (vol z {vol_z:.1f})",
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(close_px + (close_px - stop) * reward_risk, 4),
                trail_stop_dist=round(close_px - stop, 4),
            )

        if is_gap_down and close_px < vwap and ema9 < ema20 and close_px < open_px:
            stop = ema20 + atr
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=round(confidence, 4),
                strategy=self.name,
                reason=f"Gap down continuation breakdown (vol z {vol_z:.1f})",
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(close_px - (stop - close_px) * reward_risk, 4),
                trail_stop_dist=round(stop - close_px, 4),
            )

        return None
