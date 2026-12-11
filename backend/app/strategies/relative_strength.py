"""Relative Strength Strategy - Event Driven.

Trades the RELATIVE_LAG event type.
Looks for an asset that is lagging the market but starting to catch up.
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
class RelativeStrength(Strategy):
    name = "relative_strength"
    description = "Trades RELATIVE_LAG events when an asset diverges from the sector."

    is_breakout = False
    evaluation_horizons = ["close"]
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 0.80,
        Regime.RANGE: 0.50,
        Regime.VOLATILE: 0.90,
    }
    default_params = {
        "reward_risk": 2.5,
        "vol_z_min": 1.0,               # lag catching up needs participation
        "skip_volatile_regime": True,   # divergence fades in panic tapes
        "long_rs_min": 0.85,            # RS longs -$1,283 vs shorts +$444
        "short_rs_max": 0.20,
        "long_vol_z_min": 1.5,
        "long_vwap_tolerance_atr": 0.5,  # near-reclaim ok, deep lag below VWAP no
        "start_time": "10:00",
        "end_time": "13:30",
        "entry_cutoff_time": "13:30",  # preset sets this; must exist in defaults or validation drops it
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._traded.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last_row = df.iloc[-1]
        close_px = float(last_row["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            self._note_own_position(symbol)
            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close_px
                )
            # Normal exits handled by SL/TP in this strategy
            return None

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Strict RELATIVE_LAG Entry & Exit Rules
        # ORIGINAL INTENT: Relaxed RS threshold to 0.65/0.35, used 20-bar lookback, allowed above-VWAP, and used trailing stops.
        # REASON FOR CHANGE: Generated 84 noisy trades instead of 4 disciplined catchup setups.
        # Restoring 51cb247 criteria (RS > 0.8, dist_vwap < 0, 30-bar lookback, fixed TP) eliminates false breakouts.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not self._entry_allowed(ctx, symbol, today):
        #     return None
        # lookback = min(len(df) - 1, 20)
        # ...
        # if ctx.rs_score is not None and ctx.rs_score >= 0.65 and close_px > local_high:
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-14]: Unify Re-Entry Policy & Fix Lookback (P1-16, P1-17)
        # ORIGINAL INTENT: (symbol, today) in self._traded permanently blocked same-day re-entry,
        # and iloc[-30:-1] yielded only 29 closed bars.
        # REASON FOR CHANGE: Enforce single canonical re-entry owner via _entry_allowed, and look back
        # full 30 closed bars (-31:-1) excluding current forming bar.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if (symbol, today) in self._traded:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if ctx.position is not None:
            # Another strategy holds this symbol: never generate an entry
            # against its position; just drop our stale per-trade state.
            self._clear_flat_state(symbol)
            return None
        self._clear_flat_state(symbol)

        if not self._entry_allowed(ctx, symbol, today):
            return None
        # Log-driven cutoff 2026-12-11: no late-morning/midday entries.
        _end = self.params.get("end_time") or self.params.get("entry_cutoff_time")
        if _end and now_time >= time.fromisoformat(str(_end)):
            return None
        # =============================================================================

        if ctx.event_type != EventType.RELATIVE_LAG:
            return None

        # =============================================================================
        # [MODIFIED 2026-10-14]: Require Volume Participation & Skip Volatile Regime (P1-16 / Finding 6)
        # ORIGINAL INTENT: Read vol_z from facts but never enforced it against vol_z_min, allowing
        # entries with zero institutional participation or during market panic.
        # REASON FOR CHANGE: Enforce vol_z >= vol_z_min (default 1.0) and skip Regime.VOLATILE to avoid
        # low-volume drift traps and panic tape losses.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # vol_z = ctx.facts.volume_z
        # dist_vwap = ctx.facts.distance_from_vwap_pct
        # atr = float(last_row.get("atr14", close_px * 0.015))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Volatile regime derisks in the pipeline (was a hard skip).

        vol_z = ctx.facts.volume_z
        vol_z_min = float(self.params.get("vol_z_min", 1.0) or 1.0)
        if vol_z is not None and vol_z < vol_z_min:
            return None

        dist_vwap = ctx.facts.distance_from_vwap_pct
        atr = float(last_row.get("atr14", close_px * 0.015))
        _vwap_chk = float(last_row.get("vwap", close_px))
        if not (math.isfinite(close_px) and math.isfinite(atr) and atr > 0
                and math.isfinite(_vwap_chk) and _vwap_chk > 0):
            return None  # NaN atr/vwap would emit a Signal with a NaN stop
        # =============================================================================

        # Local 30-bar high/low for breakout confirmation
        local_df = df.iloc[-31:-1]
        if local_df.empty:
            return None

        local_high = float(local_df["high"].max())
        local_low = float(local_df["low"].min())

        # Long setup (Sector strong, stock lagged but is breaking out)
        _start = self.params.get("start_time")
        if _start and now_time < time.fromisoformat(str(_start)):
            return None
        # Long fix: require VWAP reclaim (not catching a lagging fall below
        # VWAP), stronger RS and volume than the short side.
        _vwap_now = float(last_row.get("vwap", close_px))
        if (ctx.rs_score is not None and ctx.rs_score > float(self.params.get("long_rs_min", 0.85))
                and close_px >= _vwap_now - float(self.params.get('long_vwap_tolerance_atr', 0.5)) * atr and close_px > local_high
                and (vol_z is None or vol_z >= float(self.params.get("long_vol_z_min", 1.5)))):
            vwap_val = float(last_row.get("vwap", close_px))
            is_sound, _ = _entry_location_assessment(symbol, close_px, vwap_val, atr, OrderSide.BUY, max_stretch_atr=3.5)
            if not is_sound:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-14]: Defer Day Gate to note_entry_result / mark_traded (P1-17)
            # ORIGINAL INTENT: Added to _traded immediately upon signal generation.
            # REASON FOR CHANGE: If an entry is rejected by risk/limits, unapproved signals burned the day.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._traded.add((symbol, today))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Consumed via mark_traded(symbol, today) on engine order approval
            # =============================================================================
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=0.8,
                strategy=self.name,
                reason=f"RELATIVE_LAG Event: RS {ctx.rs_score:.2f} > 0.8, breaking local high",
                price=close_px,
                stop_loss=round(close_px - 1.5 * atr, 4),
                take_profit=round(close_px + 1.5 * atr * self.params["reward_risk"], 4),
            )

        # Short setup (Sector weak, stock lagged but is breaking down)
        if (ctx.rs_score is not None and ctx.rs_score < float(self.params.get("short_rs_max", 0.2))
                and dist_vwap > 0 and close_px < local_low):
            vwap_val = float(last_row.get("vwap", close_px))
            is_sound, _ = _entry_location_assessment(symbol, close_px, vwap_val, atr, OrderSide.SELL, max_stretch_atr=3.5)
            if not is_sound:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-14]: Defer Day Gate to note_entry_result / mark_traded (P1-17)
            # ORIGINAL INTENT: Added to _traded immediately upon signal generation.
            # REASON FOR CHANGE: If an entry is rejected by risk/limits, unapproved signals burned the day.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._traded.add((symbol, today))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Consumed via mark_traded(symbol, today) on engine order approval
            # =============================================================================
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=0.8,
                strategy=self.name,
                reason=f"RELATIVE_LAG Event: RS {ctx.rs_score:.2f} < 0.2, breaking local low",
                price=close_px,
                stop_loss=round(close_px + 1.5 * atr, 4),
                take_profit=round(close_px - 1.5 * atr * self.params["reward_risk"], 4),
            )

        return None
        # =============================================================================
