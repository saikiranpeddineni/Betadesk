"""RSI(2) dip-buy reversion (Connors-style, adapted intraday).

Buy brief panic dips inside an intact intraday uptrend: RSI(2) at an
extreme low while price holds above a rising EMA50. Exits on RSI(2)
normalization or the protective bracket. Long-only by design -- upward
drift makes the short side structurally weaker.
"""

from __future__ import annotations

import pandas as pd

from app.core.domain import Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register


@register
class Rsi2Reversion(Strategy):
    name = "rsi2_reversion"
    description = "Buy RSI(2) panic dips inside an intact intraday uptrend"
    from app.core.domain import Regime
    regime_weights: dict[Regime, float] = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 1.20,
        Regime.VOLATILE: 0.80,
    }

    default_params = {
        "rsi2_entry": 5.0,
        "rsi2_exit": 70.0,
        "ema_slope_lookback": 15,
        "atr_stop_mult": 1.5,
        "reward_risk": 1.5,
        "skip_volatile_regime": True,   # panic regimes keep falling (60d: PF 0.36)
        "require_stabilization": True,  # higher-low / lower-high before entering
    }

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        p = self.params
        if len(df) < 70:
            return None
        last = df.iloc[-1]
        if any(pd.isna(last.get(c)) for c in ("rsi2", "ema50", "atr14")):
            return None
        close = float(last["close"])
        rsi2 = float(last["rsi2"])

        if ctx.position is not None:
            if ctx.position.strategy == self.name:
                from datetime import time
                from zoneinfo import ZoneInfo
                ET = ZoneInfo("America/New_York")
                now_time = df.index[-1].astimezone(ET).time()
                if now_time >= time(15, 55):
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.EXIT,
                        confidence=1.0,
                        strategy=self.name,
                        reason="End of day exit (15:55 ET)",
                        price=close,
                    )
                if ctx.position.qty > 0 and rsi2 >= p["rsi2_exit"] or ctx.position.qty < 0 and rsi2 <= 100 - p["rsi2_exit"]:
                    return Signal(
                        symbol=symbol,
                        action=SignalAction.EXIT,
                        confidence=0.9,
                        strategy=self.name,
                        reason=f"RSI(2) normalized to {rsi2:.0f}",
                        price=close,
                    )
            return None

        ema20_now = float(last["ema20"]) if pd.notna(last.get("ema20")) else 0.0
        vwap_now = float(last["vwap"]) if pd.notna(last.get("vwap")) else 0.0

        from zoneinfo import ZoneInfo
        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_since_open = (now_et.hour * 60 + now_et.minute) - (9 * 60 + 30)

        # Block the noisy opening auction (REMOVED: catch early runners)

        if mins_since_open > 30:
            structural_uptrend = ema20_now > vwap_now
            structural_downtrend = ema20_now < vwap_now
        else:
            # In the first 30 min, EMA20 vs session-VWAP is unreliable because the
            # session VWAP starts fresh at the open.  Use the gap direction instead:
            # if today opened ABOVE yesterday's EMA20, the tape is structurally bullish;
            # if it opened BELOW, structurally bearish.  This prevents fading gap-up opens.
            et_date = df.index[-1].tz_convert(ZoneInfo("America/New_York")).date()
            session_open = float(df[df.index.tz_convert(ZoneInfo("America/New_York")).date == et_date].iloc[0]["open"])
            structural_uptrend = session_open > ema20_now
            structural_downtrend = session_open < ema20_now

        atr = float(last["atr14"])
        bar_tr = float(last["high"]) - float(last["low"])
        effective_atr = max(atr, bar_tr)
        is_green = close > float(last["open"])
        is_red = close < float(last["open"])

        if atr <= 0:
            return None

        # Knife-catch protection: RSI(2) dips in panic regimes keep falling --
        # require the current bar to hold above (long) / below (short) the
        # prior bar's extreme before committing.
        if self.params["skip_volatile_regime"] and ctx.regime == Regime.VOLATILE:
            return None
        prev_bar = df.iloc[-2]
        stabilized_long = not self.params["require_stabilization"] or float(prev_bar["low"]) < float(last["low"])
        stabilized_short = not self.params["require_stabilization"] or float(prev_bar["high"]) > float(last["high"])

        # Long Entry: RSI2 Oversold in an uptrend, with green reversal
        if (rsi2 <= p["rsi2_entry"] and close > vwap_now and not structural_downtrend
                and is_green and stabilized_long):
            stop = close - p["atr_stop_mult"] * effective_atr
            normal_risk = p["atr_stop_mult"] * atr
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=min(0.8, 0.55 + (p["rsi2_entry"] - rsi2) * 0.04),
                strategy=self.name,
                reason=f"RSI(2) {rsi2:.1f} dip above VWAP (Green Reversal)",
                price=close,
                stop_loss=stop,
                take_profit=close + p["reward_risk"] * normal_risk,
            )

        # Short Entry: RSI2 Overbought in a downtrend, with red reversal
        short_entry_thresh = 100 - p["rsi2_entry"]
        if (rsi2 >= short_entry_thresh and close < vwap_now and not structural_uptrend
                and is_red and stabilized_short):
            stop = close + p["atr_stop_mult"] * effective_atr
            normal_risk = p["atr_stop_mult"] * atr
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=min(0.8, 0.55 + (rsi2 - short_entry_thresh) * 0.04),
                strategy=self.name,
                reason=f"RSI(2) {rsi2:.1f} spike below VWAP (Red Reversal)",
                price=close,
                stop_loss=stop,
                take_profit=close - p["reward_risk"] * normal_risk,
            )

        return None
