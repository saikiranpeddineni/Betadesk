"""Reversal Strategy - Event Driven.

Trades the REVERSAL event type, looking for extreme displacements
that show signs of rejection (exhaustion).
"""

from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.events import EventType

ET = ZoneInfo("America/New_York")

@register
class VwapReversion(Strategy):
    name = "vwap_reversion"  # Keeping internal name same so settings still match
    description = "Trades REVERSAL events from extreme displacements."
    default_params = {
        "atr_stop_mult": 1.5,
        "min_target_atr": 0.5,
        "skip_volatile_regime": True,   # knife-catch protection
        "require_stabilization": True,  # higher-low (long) / lower-high (short)
        "max_entry_vol_z": 6.0,         # volume climax = falling blade; stand aside
    }

    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 0.40,    # Permit extreme exhaustion fades
        Regime.TREND_DOWN: 0.40,  # Permit extreme exhaustion fades
        Regime.RANGE: 1.30,      # Mean reversion thrives in range-bound chop
        Regime.VOLATILE: 0.50,   # Selective in volatile market conditions
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._scaled_out: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._scaled_out.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        last = df.iloc[-1]
        close = float(last["close"])
        open_px = float(last["open"])
        high_px = float(last["high"])
        low_px = float(last["low"])
        candle_range = max(high_px - low_px, 1e-6)
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Scale-Out & Runner Management) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            vwap = float(last.get("vwap", close))
            today = df.index[-1].tz_convert(ET).date()

            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close
                )

            # =============================================================================
            # [MODIFIED 2026-10-12]: Substantive Reversion Threshold for Scale-Out
            # ORIGINAL INTENT: Banked 50% at VWAP immediately upon contact, even if gain was only $0.05.
            # REASON FOR CHANGE: Micro-crumb scale-outs ($3-$15) cut position sizes before price can expand.
            # Require at least 0.8R or 1.0 ATR expansion before banking half, preserving full position
            # size for genuine runner acceleration.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if (symbol, today) not in self._scaled_out:
            #     if (ctx.position.qty > 0 and close >= vwap) or (ctx.position.qty < 0 and close <= vwap):
            #         self._scaled_out.add((symbol, today))
            #         return Signal(
            #             symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
            #             strategy=self.name, reason="Reversion achieved (hit VWAP) -- banking 50% profit to let runner ride", price=close
            #         )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if (symbol, today) not in self._scaled_out:
                hit_vwap = (ctx.position.qty > 0 and close >= vwap) or (ctx.position.qty < 0 and close <= vwap)
                if hit_vwap:
                    atr = float(last.get("atr14", close * 0.01))
                    risk = abs(ctx.position.avg_entry_price - ctx.position.stop_loss) if ctx.position.stop_loss else atr
                    cur_gain = (close - ctx.position.avg_entry_price) if ctx.position.qty > 0 else (ctx.position.avg_entry_price - close)
                    if cur_gain >= max(0.8 * risk, 1.0 * atr):
                        self._scaled_out.add((symbol, today))
                        return Signal(
                            symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
                            strategy=self.name, reason="Reversion achieved (hit VWAP) -- banking 50% profit to let runner ride", price=close
                        )
            # =============================================================================

            return None

        # --- Entry Logic ---

        # Only process REVERSAL events
        if ctx.event_type != EventType.REVERSAL:
            return None

        atr = float(last.get("atr14", close * 0.01))
        vwap = float(last.get("vwap", close))
        dist_vwap = ctx.facts.distance_from_vwap_pct

        # On active trend days, permit fading overextensions (>= 1.8 ATR from VWAP)
        if ctx.regime in (Regime.TREND_UP, Regime.TREND_DOWN):
            if abs(close - vwap) < 1.8 * atr:
                return None

        if self.params["skip_volatile_regime"] and ctx.regime == Regime.VOLATILE:
            return None
        vol_z = float(last.get("vol_z", 0.0))
        if self.params["max_entry_vol_z"] is not None and vol_z > self.params["max_entry_vol_z"]:
            return None

        # Ensure we have enough room to target (at least 1.0 ATR from VWAP)
        if abs(close - vwap) < 1.0 * atr:
            return None

        prev = df.iloc[-2]
        confidence = 0.75

        is_green = close > open_px
        is_red = close < open_px

        lower_wick = min(open_px, close) - low_px
        lower_wick_ratio = lower_wick / candle_range

        upper_wick = high_px - max(open_px, close)
        upper_wick_ratio = upper_wick / candle_range

        prev_bar = df.iloc[-2] if len(df) >= 2 else last
        stabilized_long = not self.params.get("require_stabilization", True) or float(last["low"]) >= float(prev_bar["low"])
        stabilized_short = not self.params.get("require_stabilization", True) or float(last["high"]) <= float(prev_bar["high"])

        # Long Entry: Downside displacement + exhaustion wick + green rejection candle + stabilization
        if dist_vwap < 0 and is_green and lower_wick_ratio >= 0.20 and stabilized_long:
            # =============================================================================
            # [MODIFIED 2026-10-12]: Widen Reversal Stop Buffer to 0.45 ATR (Anti-Sweep Buffer)
            # ORIGINAL INTENT: Placed stop at low_px - 0.25 * atr.
            # REASON FOR CHANGE: Forensic audit revealed reversals were frequently tagged by opening
            # microstructure wicks (0.25 ATR) before reversing +2R to +4R towards VWAP. Widening to 0.45 ATR
            # protects against liquidity sweeps while keeping downside risk tightly capped.
            # SAFE ROLLBACK: Previous stop calculation preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop = low_px - 0.25 * atr
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            stop = low_px - 0.45 * atr
            # =============================================================================
            risk = close - stop
            if risk <= 0:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-12]: Omit Static Broker Take-Profit & Scale-Out Targets for Runners
            # ORIGINAL INTENT: Set take_profit=vwap and scale_out_target=1.0*risk as broker brackets.
            # REASON FOR CHANGE: When entries have static take_profit or scale_out_target at the broker,
            # tiny moves (e.g. 5-30 cents) trigger automatic broker limit fills for micro-dollar crumbs
            # ($0.32 to $11), completely bypassing runner expansion. Omitting broker take-profit (omit_take_profit=True)
            # keeps downside 100% protected while letting the engine dynamic trail manage multi-R runners.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_LONG,
            #     confidence=confidence,
            #     strategy=self.name,
            #     reason=f"Exhaustion Downside Reversal ({dist_vwap:.1f}% below VWAP, wick {lower_wick_ratio:.2f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     take_profit=round(vwap, 4),
            #     scale_out_target=round(close + 1.0 * risk, 4),
            #     trail_stop_dist=round(risk, 4),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=f"Exhaustion Downside Reversal ({dist_vwap:.1f}% below VWAP, wick {lower_wick_ratio:.2f})",
                price=close,
                stop_loss=round(stop, 4),
                take_profit=None,
                scale_out_target=None,
                omit_take_profit=True,
                trail_stop_dist=round(risk, 4),
            )
            # =============================================================================

        # Short Entry: Upside displacement + exhaustion wick + red rejection candle + stabilization
        if dist_vwap > 0 and is_red and upper_wick_ratio >= 0.20 and stabilized_short:
            # =============================================================================
            # [MODIFIED 2026-10-12]: Widen Reversal Short Stop Buffer to 0.45 ATR
            # ORIGINAL INTENT: Placed stop at high_px + 0.25 * atr.
            # REASON FOR CHANGE: Prevent false liquidity sweeps on exhaustion short setups.
            # SAFE ROLLBACK: Previous stop calculation preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop = high_px + 0.25 * atr
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            stop = high_px + 0.45 * atr
            # =============================================================================
            risk = stop - close
            if risk <= 0:
                return None
            # =============================================================================
            # [MODIFIED 2026-10-12]: Omit Static Broker Take-Profit & Scale-Out Targets for Short Runners
            # ORIGINAL INTENT: Set take_profit=vwap and scale_out_target=1.0*risk as broker brackets.
            # REASON FOR CHANGE: Micro-crumb broker fills prevent runner compounding.
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_SHORT,
            #     confidence=confidence,
            #     strategy=self.name,
            #     reason=f"Exhaustion Upside Reversal ({dist_vwap:.1f}% above VWAP, wick {upper_wick_ratio:.2f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     take_profit=round(vwap, 4),
            #     scale_out_target=round(close - 1.0 * risk, 4),
            #     trail_stop_dist=round(risk, 4),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=f"Exhaustion Upside Reversal ({dist_vwap:.1f}% above VWAP, wick {upper_wick_ratio:.2f})",
                price=close,
                stop_loss=round(stop, 4),
                take_profit=None,
                scale_out_target=None,
                omit_take_profit=True,
                trail_stop_dist=round(risk, 4),
            )
            # =============================================================================

        return None
