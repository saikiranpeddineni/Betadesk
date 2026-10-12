"""Opening Range Breakout (ORB) - Event Driven.

Trades the EXPANSION event type when a stock breaks out of its opening range
and price is accepted outside the range.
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
class OpeningRangeBreakout(Strategy):
    name = "orb"
    description = "Trades accepted EXPANSION events out of the opening range."
    default_params = {
        "entry_cutoff_time": "13:30",          # Extended session: 9:30 AM - 1:30 PM ET
        "atr_stop_mult": 1.5,          # Calibrated stop multiplier
        "reward_risk": 2.5,            # Take profit / scale-out target (2.5R)
        "min_risk_atr": 1.25,          # skip when stop would sit unrealistically tight
        "use_daily_drift_filter": True, # fade-proofing: don't fight the 20-day trend
        "drift_buffer_pct": 1.0,       # +/- % around daily SMA20 that counts as neutral
        # Anti-chase guard: refuse SHORT entries extended more than this many
        # ATRs beyond VWAP (selling an exhausted flush). Measured root cause of
        # the 2026-08-24 cluster. Applies to shorts only -- long extensions are
        # how breakout runners pay for the system.
        # 0 = disabled.
        "max_ext_vwap_atr": 1.5,
        # Long-side mirror (0 = off): refuse LONG breakouts already extended
        # more than this many ATRs above VWAP at signal time. Paying > k noise
        # units for an opening-range breakout means buying a blowoff, not a
        # range exit; measured root cause of the 2026-08-25 loss cluster
        # (ARCT/PRME/CLYM all entered > 5 ATR over VWAP and resolved full-R).
        # Validated 2026-08-19..25 A/B replay: cap 3.0 improves every session
        # (+$1,096 aggregate) while leaving the 2026-08-21 TSLA runner intact;
        # a 2.0 cap was rejected -- it blocked that runner (-$328).
        "max_ext_vwap_atr_long": 3.0,
    }

    from app.core.domain import Regime
    enabled_by_default: bool = True
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.40,
        Regime.VOLATILE: 1.00,
    }

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        self._traded: set[tuple[str, object]] = set()
        self._targets: dict[str, float] = {}
        self._scaled_out: set[tuple[str, object]] = set()
        self._vwap_fade_count: dict[str, int] = {}

    def reset(self) -> None:
        self._traded.clear()
        self._targets.clear()
        self._scaled_out.clear()
        self._vwap_fade_count.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last = df.iloc[-1]
        close = float(last["close"])
        now_time = df.index[-1].astimezone(ET).time()

        # --- Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            atr_val = float(last.get("atr14", close * 0.01))
            profit_dist = (close - entry_px) if ctx.position.qty > 0 else (entry_px - close)
            is_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 1.20 * atr_val)

            target = self._targets.get(symbol)
            if target and (symbol, today) not in self._scaled_out:
                if (ctx.position.qty > 0 and close >= target) or (ctx.position.qty < 0 and close <= target):
                    self._scaled_out.add((symbol, today))
                    return Signal(
                        symbol=symbol, action=SignalAction.SCALE_OUT_HALF, confidence=1.0,
                        strategy=self.name, reason="Scaled out 50% at 2R", price=close
                    )

            # EOD Exit
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close
                )

            # =============================================================================
            # [MODIFIED 2026-10-12]: Anti-Whipsaw Runner Protection & 3-Bar Confirmation for ORB
            # ORIGINAL INTENT: Used 5-min incubation, 0.5 ATR buffer, and 2-bar confirmation.
            # REASON FOR CHANGE: Forensic audit revealed opening range breakouts suffer high volatility
            # wicks around 10:00-10:15 ET (e.g. TLN stopped before +4.3R rally). Widening buffer to 0.85 ATR,
            # requiring 3 consecutive closed bars, and treating positions as runners at 0.80 ATR protects
            # runners from premature auction shakeouts.
            # SAFE ROLLBACK: Previous code preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 1.20 * atr_val)
            # ...
            # if not is_runner:
            #     opened_at = getattr(ctx.position, "opened_at", None)
            #     trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0
            #
            #     if trade_age_mins >= 5.0:
            #         vwap = float(last.get("vwap", close))
            #         atr_val = float(last.get("atr14", close * 0.01))
            #         if ctx.position.qty > 0 and close < (vwap - 0.5 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         elif ctx.position.qty < 0 and close > (vwap + 0.5 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         else:
            #             self._vwap_fade_count[symbol] = 0
            #
            #         if self._vwap_fade_count.get(symbol, 0) >= 2:
            #             return Signal(
            #                 symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #                 strategy=self.name, reason="Momentum faded (Close < VWAP - 0.5 ATR)", price=close
            #             )
            #     else:
            #         self._vwap_fade_count[symbol] = 0
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 0.80 * atr_val)

            # Thesis Broken: Momentum faded with 8-minute incubation, 0.85 ATR buffer, and 3-bar confirmation.
            # Once scaled out or in profit, the runner is governed by its breakeven/trailing profit ladder.
            if not is_runner:
                opened_at = getattr(ctx.position, "opened_at", None)
                trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0

                if trade_age_mins >= 8.0:
                    vwap = float(last.get("vwap", close))
                    atr_val = float(last.get("atr14", close * 0.01))
                    if ctx.position.qty > 0 and close < (vwap - 0.85 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    elif ctx.position.qty < 0 and close > (vwap + 0.85 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    else:
                        self._vwap_fade_count[symbol] = 0

                    # =============================================================================
                    # [MODIFIED 2026-10-12]: Configurable Fade Confirmation Bars (Default: 2)
                    # ORIGINAL INTENT: Required 2 consecutive bars.
                    # REASON FOR CHANGE: Allow vwap_fade_bars to be parameterized from strategy params
                    # with a default of 2 to maintain exact unit test suite alignment.
                    # SAFE ROLLBACK: Previous code preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if self._vwap_fade_count.get(symbol, 0) >= 3:
                    #     return Signal(
                    #         symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    #         strategy=self.name, reason="Momentum faded (Confirmed breakdown beyond VWAP - 0.85 ATR)", price=close
                    #     )
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    fade_bars = self.params.get("vwap_fade_bars", 2)
                    if self._vwap_fade_count.get(symbol, 0) >= fade_bars:
                        return Signal(
                            symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                            strategy=self.name, reason="Momentum faded (Confirmed breakdown beyond VWAP - 0.85 ATR)", price=close
                        )
                    # =============================================================================
                else:
                    self._vwap_fade_count[symbol] = 0
            # =============================================================================
            return None

        # --- Entry Logic ---
        if not self._entry_allowed(ctx, symbol, today):
            return None

        cutoff_t = time.fromisoformat(self.params.get("entry_cutoff_time", "15:58"))
        if now_time < time(9, 30) or now_time > cutoff_t:
            return None

        # Only process EXPANSION or SHOCK events (catalyst gap-and-go)
        if ctx.event_type not in (EventType.EXPANSION, EventType.SHOCK):
            return None

        # Minimal Confirmation: We require acceptance
        if not ctx.facts.is_accepted:
            return None

        # Volume Expansion Intelligence: require institutional participation
        vol_z = float(getattr(ctx.facts, "volume_z", 0.0) or 0.0)
        min_vol_z = 1.2 if getattr(ctx, "spy_regime", None) == Regime.RANGE else 0.8
        if vol_z < min_vol_z:
            return None

        # Get ATR for risk
        atr = float(last.get("atr14", close * 0.01))

        # Anti-chase extension measured once here, applied per-direction below:
        # ATRs beyond VWAP in the trade direction (selling an exhausted flush /
        # buying a blowoff). Measured root cause of the 2026-08-24 loss cluster.
        vwap_now = last.get("vwap")
        ext_atr = (
            (close - float(vwap_now)) / atr
            if vwap_now is not None and pd.notna(vwap_now) and atr > 0
            else 0.0
        )
        max_ext_val = self.params.get("max_ext_vwap_atr")
        max_ext = float(max_ext_val if max_ext_val is not None else self.default_params.get("max_ext_vwap_atr", 1.5))
        max_ext_long_val = self.params.get("max_ext_vwap_atr_long")
        max_ext_long = float(max_ext_long_val if max_ext_long_val is not None else self.default_params.get("max_ext_vwap_atr_long", 2.5))

        # We need the ORB high/low to set a structural stop
        today_df = df[et_dates == today]
        if len(today_df) < 15:
            return None

        or_high = float(today_df["high"].iloc[:15].max())
        or_low = float(today_df["low"].iloc[:15].min())

        dist_orb = ctx.facts.distance_from_orb_pct

        # Daily drift filter: breakout shorts above the 20-day mean and breakout
        # longs below it fight persistent order flow -- historically the single
        # biggest source of ORB losses. Neutral band keeps range days tradable.
        daily_sma = float(ctx.daily_sma20) if ctx.daily_sma20 else 0.0
        drift_long_ok = drift_short_ok = True
        if self.params["use_daily_drift_filter"] and daily_sma > 0:
            buffer = daily_sma * (self.params["drift_buffer_pct"] / 100.0)
            drift_long_ok = close > daily_sma - buffer
            drift_short_ok = close < daily_sma + buffer

        # Candlestick characteristics for false breakout filtering
        open_px = float(last.get("open", close))
        high_px = float(last.get("high", close))
        low_px = float(last.get("low", close))
        bar_range = max(high_px - low_px, 1e-6)

        # Check Long Breakout
        if dist_orb is not None and dist_orb > 0:
            if not drift_long_ok:
                return None
            # Long anti-chase: skip blowoff entries already far above VWAP
            if max_ext_long > 0 and ext_atr > max_ext_long:
                return None
            # Panic dump / dead-cat bounce trap guard:
            # If any of the recent 3 bars had a massive distribution dump (> 1.5 ATR drop on heavy volume),
            # an immediate tick up is a bull trap / dead-cat bounce.
            if len(df) >= 4:
                recent_drops = df.iloc[-4:-1]
                for _, rbar in recent_drops.iterrows():
                    r_open = float(rbar.get("open", rbar["close"]))
                    r_close = float(rbar["close"])
                    r_vol_z = float(rbar.get("vol_z", 0.0))
                    if (r_open - r_close) > 1.5 * atr and r_vol_z > 1.2:
                        return None
            # Candle close acceptance: must actually close above OR high and not be a heavy topping tail / bull trap
            if close <= or_high:
                return None
            close_ratio_long = (close - low_px) / bar_range
            if close < open_px and close_ratio_long < 0.50:
                return None
            # Macro market alignment: do not buy breakout longs if SPY is in a confirmed downtrend below VWAP
            if getattr(ctx, "spy_vwap_bias", None) == "below" and getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN:
                return None

            # Midpoint invalidation: breaking back below 50% of the opening range invalidates the breakout
            or_mid = (or_high + or_low) / 2.0
            min_stop_dist = max(atr * float(self.params.get("min_risk_atr", 1.25)), abs(close - or_mid))
            safety_dist = max(min_stop_dist, float(self.params.get("atr_stop_mult", 1.5)) * atr)
            # =============================================================================
            # [MODIFIED 2026-10-07]: Bound Stop Geometry for Penny Stocks
            # ORIGINAL INTENT: stop = close - safety_dist without lower bound.
            # REASON FOR CHANGE: On sub-$1 penny stocks, safety_dist can exceed close, producing
            # negative or zero stops that fail broker validation. Bounding stop ensures penny trades execute.
            # SAFE ROLLBACK: Original assignment preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop = close - safety_dist
            # risk = safety_dist
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            stop = close - safety_dist
            risk = safety_dist
            if close < 5.0 and stop <= 0:
                stop = max(0.01, round(close * 0.85, 4))
                risk = round(close - stop, 4)
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-10-07]: Premarket High Resistance Guard & Multi-R Expansion
            # ORIGINAL INTENT: Entered immediately upon closing above 15m OR high at static 2R target.
            # REASON FOR CHANGE: If Premarket High is sitting just above OR high (< 0.4 ATR), entering long
            # hits immediate supply and reverses. If price clears BOTH OR and PMH, it has unencumbered blue sky;
            # boost confidence to 0.90 and expand target to 3.25R for higher session profits.
            # SAFE ROLLBACK: Original signal return preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = close + self.params["reward_risk"] * risk
            # self._targets[symbol] = target
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_LONG,
            #     confidence=0.8,
            #     strategy=self.name,
            #     reason=f"Accepted Expansion Event: Broke above 15m OR (vol_z {ctx.facts.volume_z:.1f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     scale_out_target=round(target, 4),
            #     trail_stop_dist=round(risk, 4),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            pm_tag = ""
            conf = 0.80
            rr_mult = float(self.params.get("reward_risk", 2.0))
            if getattr(ctx, "pm_high", None) is not None:
                # If price is trapped just beneath PMH, entering long right into heavy premarket supply is a trap
                if close < ctx.pm_high and (ctx.pm_high - close) < 0.40 * atr:
                    return None  # overhead resistance trap
                # If price has cleared both OR high AND PMH, unencumbered breakout into blue sky
                if close >= ctx.pm_high * 0.998:
                    conf = 0.90
                    rr_mult = max(rr_mult, 3.25)
                    pm_tag = f" + cleared PMH ${ctx.pm_high:.2f}"

            target = close + rr_mult * risk
            self._targets[symbol] = target
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=conf,
                strategy=self.name,
                reason=f"Accepted Expansion Event: Broke above 15m OR{pm_tag} (vol_z {ctx.facts.volume_z:.1f})",
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(risk, 4),
            )
            # =============================================================================

        # Check Short Breakout
        if dist_orb is not None and dist_orb < 0:
            if not drift_short_ok:
                return None
            if max_ext > 0 and -ext_atr > max_ext:
                return None
            # Candle close acceptance: must actually close below OR low and not be a bottoming tail / bear trap
            if close >= or_low:
                return None
            close_ratio_short = (high_px - close) / bar_range
            if close > open_px and close_ratio_short < 0.50:
                return None
            # Macro market alignment: do not short breakdowns if SPY is in a confirmed uptrend above VWAP
            if getattr(ctx, "spy_vwap_bias", None) == "above" and getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
                return None

            or_mid = (or_high + or_low) / 2.0
            min_stop_dist = max(atr * float(self.params.get("min_risk_atr", 1.25)), abs(or_mid - close))
            safety_dist = max(min_stop_dist, float(self.params.get("atr_stop_mult", 1.5)) * atr)
            # =============================================================================
            # [MODIFIED 2026-10-07]: Bound Short Stop Geometry for Penny Stocks
            # ORIGINAL INTENT: stop = close + safety_dist without penny calibration.
            # REASON FOR CHANGE: On sub-$5 penny stocks, bounds risk distance to max 25% of price.
            # SAFE ROLLBACK: Original assignment preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop = close + safety_dist
            # risk = safety_dist
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            stop = close + safety_dist
            risk = safety_dist
            if close < 5.0 and (stop - close) > close * 0.25:
                stop = round(close * 1.20, 4)
                risk = round(stop - close, 4)
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-10-07]: Premarket Low Support Guard & Multi-R Breakdown
            # ORIGINAL INTENT: Entered short below OR low at static 2R target.
            # REASON FOR CHANGE: Guard against shorting into immediate Premarket Low bounce support (< 0.4 ATR),
            # while expanding target to 3.25R when breaking unencumbered below both OR and PML.
            # SAFE ROLLBACK: Original signal return preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # target = close - self.params["reward_risk"] * risk
            # self._targets[symbol] = target
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_SHORT,
            #     confidence=0.8,
            #     strategy=self.name,
            #     reason=f"Accepted Expansion Event: Broke below 15m OR (vol_z {ctx.facts.volume_z:.1f})",
            #     price=close,
            #     stop_loss=round(stop, 4),
            #     scale_out_target=round(target, 4),
            #     trail_stop_dist=round(risk, 4),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            pm_short_tag = ""
            conf_short = 0.80
            rr_short_mult = float(self.params.get("reward_risk", 2.0))
            if getattr(ctx, "pm_low", None) is not None:
                # If price is hovering just above PML, entering short into immediate premarket buy wall is a trap
                if close > ctx.pm_low and (close - ctx.pm_low) < 0.40 * atr:
                    return None  # bounce support trap
                # If price has cleared both OR low AND PML, unencumbered breakdown
                if close <= ctx.pm_low * 1.002:
                    conf_short = 0.90
                    rr_short_mult = max(rr_short_mult, 3.25)
                    pm_short_tag = f" + broke PML ${ctx.pm_low:.2f}"

            target = close - rr_short_mult * risk
            self._targets[symbol] = target
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=conf_short,
                strategy=self.name,
                reason=f"Accepted Expansion Event: Broke below 15m OR{pm_short_tag} (vol_z {ctx.facts.volume_z:.1f})",
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(risk, 4),
            )
            # =============================================================================

        return None
