"""Bollinger Band Squeeze Strategy.

Enters on volume-confirmed breakouts from low-volatility consolidation
periods (squeezes). Waits for price to break above/below the band edge
during a squeeze, then confirms the move on the next bar.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment

EVENT_WINDOW_BARS = 3  # bars to confirm after the initial breakout


@register
class BollingerBandSqueeze(Strategy):
    name = "bb_squeeze"
    description = "Volume-confirmed breakout from a Bollinger Band squeeze"
    enabled_by_default = True

    is_breakout = True
    # =============================================================================
    # [MODIFIED 2026-10-12]: Calibrate BollingerBandSqueeze ML Threshold to 0.48
    # ORIGINAL INTENT: ml_threshold = 0.53
    # REASON FOR CHANGE: Align with calibrated 0.48 system threshold.
    # SAFE ROLLBACK: Previous setting preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_threshold = 0.53
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    ml_threshold = 0.48
    # =============================================================================
    evaluation_horizons = ["60m", "close"]
    # =============================================================================
    # [MODIFIED 2026-10-17]: Calibrate BB Squeeze Regime Weight for Range Regimes
    # ORIGINAL INTENT: Regime.RANGE: 0.40 was set under the assumption that range-bound setups fail.
    # REASON FOR CHANGE: Squeezes inherently develop during low-volatility ranges. An artificial 0.40 weight
    # suppressed composite scores below MIN_COMPOSITE_SCORE (0.20), filtering out all valid squeeze breakouts.
    # SAFE ROLLBACK: Previous dictionary preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regime_weights = {
    #     Regime.TREND_UP: 1.20,
    #     Regime.TREND_DOWN: 1.20,
    #     Regime.RANGE: 0.40,
    #     Regime.VOLATILE: 0.80,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.90,
        Regime.VOLATILE: 0.70,
    }
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-19]: Calibrate BB Squeeze to AlphaBot High-Margin Compression Standards
    # ORIGINAL INTENT: Loose thresholds (width_percentile_threshold: 0.35, vol_z_min: 0.2, min_minutes: 0)
    # caused premature false entries, leading to bb_squeeze being disabled in active_settings.
    # REASON FOR CHANGE: AlphaBot Master generated +$628.45 on Nov 18 (SLS +$509.39, AVGO +$119.06)
    # by enforcing extreme coil compression (width <= 0.15), institutional volume (vol_z >= 1.0),
    # 2.5R reward:risk, and 15-minute opening range establishment. Calibrating Betadesk to AlphaBot's
    # parameters captures these massive compression breakouts while Betadesk's trailing runner engine
    # compounds peak returns.
    # SAFE ROLLBACK: Previous default_params preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_params = {
    #     "width_percentile_lookback": 100,
    #     "width_percentile_threshold": 0.35,
    #     "vol_z_min": 0.2,
    #     "atr_stop_mult": 2.0,
    #     "reward_risk": 2.0,
    #     "use_trend_filter": True,
    #     "min_minutes_since_open": 0,
    #     "block_lunch": False,
    #     "max_ext_vwap_atr": 2.5,
    #     "event_window_bars": EVENT_WINDOW_BARS,
    # }
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    default_params = {
        "width_percentile_lookback": 100,
        "width_percentile_threshold": 0.15,  # AlphaBot standard: extreme compression coil only (stricter than fix-branch 0.20)
        "vol_z_min": 1.0,                    # AlphaBot standard: institutional volume expansion
        "short_vol_z_min": 1.5,  # bb shorts -$1,826 vs longs +$1,094 (fix-branch asymmetry)
        "atr_stop_mult": 2.0,
        "reward_risk": 2.5,                  # AlphaBot standard: 2.5R target expansion
        "min_profit_pct": 0.035,             # AlphaBot standard: 3.5% minimum profit target floor
        "breakout_buffer_atr": 0.2,          # AlphaBot standard: 0.2 ATR buffer against wick fakeouts
        "min_target_atr": 0.5,               # AlphaBot standard: economic gate (target >= 0.5 ATR)
        "min_price": 5.0,                    # AlphaBot standard: reject microcaps/penny stocks
        "use_trend_filter": True,
        "min_minutes_since_open": 30,  # fix-branch: avoid toxic 09:30 bucket (stricter than master 15m)
        "block_lunch": False,
        "max_ext_vwap_atr": 2.5,             # anti-chase: reject breakouts already extended > 2.5 ATR from VWAP
        "event_window_bars": EVENT_WINDOW_BARS,
    }
    # =============================================================================

    def __init__(self, params: dict | None = None, enabled: bool = True) -> None:
        super().__init__(params, enabled)
        # {symbol: {"long": {"ts": Timestamp, "emitted": bool}, ...}}
        self._events: dict[str, dict[str, dict]] = {}
        self._vwap_fade_count: dict[str, int] = {}
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._events.clear()
        self._vwap_fade_count.clear()
        self._traded.clear()

    def _set_event(self, symbol: str, side: str, event_ts, bar_idx: int) -> None:
        if symbol not in self._events:
            self._events[symbol] = {}
        self._events[symbol][side] = {"ts": event_ts, "emitted": False}

    def _peek_event(self, symbol: str, side: str, current_ts, window: int) -> bool:
        """True if a breakout event is confirmable on this bar, WITHOUT
        consuming it. Timestamp-based: works with any window length (the
        old bar-index version compared against len(df), constant on the
        engine's rolling window, so it could never confirm).

        Peek/consume split: on_bar runs many gates after confirmation; if
        the event were consumed up front, any gate rejecting this bar
        would burn the confirmation for the whole window. The event is
        consumed only when a Signal is actually returned.
        """
        if symbol not in self._events or side not in self._events[symbol]:
            return False
        event = self._events[symbol][side]
        if event["emitted"]:
            return False
        try:
            elapsed = int((pd.Timestamp(current_ts) - pd.Timestamp(event["ts"])).total_seconds() // 60)
        except Exception:
            return False
        if 1 <= elapsed <= window:
            return True
        if elapsed > window:
            self._events[symbol].pop(side, None)
        return False

    def _consume_event(self, symbol: str, side: str) -> None:
        event = self._events.get(symbol, {}).get(side)
        if event is not None:
            event["emitted"] = True

    def _check_and_consume_event(self, symbol: str, side: str, current_ts, window: int) -> bool:
        """Back-compat wrapper: peek + consume in one step."""
        if self._peek_event(symbol, side, current_ts, window):
            self._consume_event(symbol, side)
            return True
        return False

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty:
            return None
        last = df.iloc[-1]
        p = self.params

        # Early exit management for open positions (VWAP Trailing Runner)
        if ctx.position is not None:
            if ctx.position.strategy != self.name:
                self._clear_flat_state(symbol)
                return None
            self._note_own_position(symbol)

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
                    price=float(last["close"]),
                )

            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            close_px = float(last["close"])
            atr_val = float(last["atr14"]) if pd.notna(last.get("atr14")) else close_px * 0.01
            profit_dist = (close_px - entry_px) if ctx.position.qty > 0 else (entry_px - close_px)
            has_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 1.20 * atr_val)

            # Once expanded into a runner or scaled out, do NOT kill on 1-min VWAP dips --
            # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            if not has_runner:
                opened_at = getattr(ctx.position, "opened_at", None)
                trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0

                if trade_age_mins >= 5.0:
                    close_px = float(last["close"])
                    vwap = float(last["vwap"]) if pd.notna(last.get("vwap")) else close_px
                    atr_val = float(last["atr14"]) if pd.notna(last.get("atr14")) else close_px * 0.01

                    if ctx.position.qty > 0 and close_px < (vwap - 0.5 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    elif ctx.position.qty < 0 and close_px > (vwap + 0.5 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    else:
                        self._vwap_fade_count[symbol] = 0

                    if self._vwap_fade_count.get(symbol, 0) >= 2:
                        return Signal(
                            symbol=symbol,
                            action=SignalAction.EXIT,
                            confidence=0.9,
                            strategy=self.name,
                            reason="Thesis invalidation (Close < VWAP - 0.5 ATR)",
                            price=close_px,
                        )
                else:
                    self._vwap_fade_count[symbol] = 0
            return None

        # Block the noisy opening auction
        from zoneinfo import ZoneInfo
        now_et = ctx.now.astimezone(ZoneInfo("America/New_York"))
        mins_since_open = (now_et.hour * 60 + now_et.minute) - (9 * 60 + 30)
        if mins_since_open < p.get("min_minutes_since_open", 0):
            return None

        # =============================================================================
        # [MODIFIED 2026-10-14]: Canonical Re-entry Management for BB Squeeze (P1-17)
        # ORIGINAL INTENT: Squeeze strategy lacked canonical _entry_allowed check, relying only on emitted set.
        # REASON FOR CHANGE: Enforce system-wide re-entry and relock policy via _entry_allowed.
        # SAFE ROLLBACK: Remove this check.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._clear_flat_state(symbol)
        today = now_et.date()
        if not self._entry_allowed(ctx, symbol, today):
            return None
        # =============================================================================

        # Block midday dead-volume chop (11:45 to 12:45 ET) if block_lunch is explicitly enabled
        minute_of_day = now_et.hour * 60 + now_et.minute
        if p.get("block_lunch", False) and (11 * 60 + 45) <= minute_of_day < (12 * 60 + 45):
            return None

        lb = int(p["width_percentile_lookback"])
        if len(df) < 25:
            return None

        prev = df.iloc[-2]
        needed = ("bb_width", "bb_upper", "bb_lower", "bb_mid", "vol_z", "atr14")
        if any(pd.isna(last.get(c)) for c in needed) or any(pd.isna(prev.get(c)) for c in ("bb_upper", "bb_lower")):
            return None

        close = float(last["close"])
        vol_z = float(last["vol_z"])
        atr = float(last["atr14"])
        if atr <= 0:
            return None

        current_ts = df.index[-1]
        window = int(p.get("event_window_bars", EVENT_WINDOW_BARS))

        # Vectorized squeeze detection: percentile rank of each bar's width within
        # the trailing lookback (rolling.rank is C-speed; replaces the per-bar loop).
        width_series = df["bb_width"]
        lb_eff = min(lb, max(len(width_series) - 6, 1))
        pct_rank = width_series.rolling(lb_eff + 1).rank(pct=True)
        squeeze_recent = bool((pct_rank.iloc[-5:] <= p["width_percentile_threshold"] + 0.01).any())

        # =============================================================================
        # [MODIFIED 2026-11-19]: Breakout Buffer ATR (0.2 ATR) to Kill Head-Fake Wick Tags (AlphaBot Parity)
        # ORIGINAL INTENT: Raw crossing over bb_upper/bb_lower fired on single-cent wick tags.
        # REASON FOR CHANGE: AlphaBot Master requires close to clear bb_upper + 0.2*ATR to eliminate false wick touches.
        # SAFE ROLLBACK: Set breakout_buffer_atr = 0.0 in params.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if squeeze_recent:
        #     crossed_up = prev["close"] <= prev["bb_upper"] and close > last["bb_upper"]
        #     crossed_down = prev["close"] >= prev["bb_lower"] and close < last["bb_lower"]
        #     if crossed_up and vol_z >= p["vol_z_min"]:
        #         self._set_event(symbol, "long", current_ts, None)
        #     if crossed_down and vol_z >= p["vol_z_min"]:
        #         self._set_event(symbol, "short", current_ts, None)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        buf_atr = float(p.get("breakout_buffer_atr", 0.2)) * atr
        if squeeze_recent:
            crossed_up = prev["close"] <= (prev["bb_upper"] + buf_atr) and close > (last["bb_upper"] + buf_atr)
            crossed_down = prev["close"] >= (prev["bb_lower"] - buf_atr) and close < (last["bb_lower"] - buf_atr)
            if crossed_up and vol_z >= p["vol_z_min"]:
                self._set_event(symbol, "long", current_ts, None)
            if crossed_down and vol_z >= p["vol_z_min"]:
                self._set_event(symbol, "short", current_ts, None)
        # =============================================================================

        # Peek only: consumption happens at Signal return (see _peek_event).
        confirmed_long = self._peek_event(symbol, "long", current_ts, window)
        confirmed_short = self._peek_event(symbol, "short", current_ts, window)

        if not confirmed_long and not confirmed_short:
            return None

        # =============================================================================
        # [MODIFIED 2026-11-19]: Penny Stock Filter & Anti-Counter-Trend Protection (AlphaBot Parity)
        # ORIGINAL INTENT: Squeeze entries lacked price floor and session open / VWAP alignment.
        # REASON FOR CHANGE: AlphaBot audit proved buying squeezes below VWAP or session open results
        # in severe drawdowns (falling knife). Enforce: price >= $5.0, long >= VWAP & open, short <= VWAP & open.
        # SAFE ROLLBACK: Remove price and session open checks.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if close < float(p.get("min_price", 5.0)):
            return None

        vwap_px = float(last.get("vwap", 0.0))
        # Session open = first bar of *today* (ET); df.iloc[0] can be a prior
        # session in the engine's rolling window.
        session_open = None
        if "open" in df.columns and len(df) > 0:
            try:
                from zoneinfo import ZoneInfo as _ZI
                from app.strategies.events import rth_session_bars as _rth
                _today_rth, _ = _rth(df)
                session_open = float(_today_rth["open"].iloc[0]) if not _today_rth.empty else None
            except Exception:
                session_open = float(df["open"].iloc[0])
        # mover_bias is the only populated source; ctx has no is_gainer /
        # is_loser attributes (dead fallbacks removed).
        is_gainer = getattr(ctx, "mover_bias", None) == "gainer"
        is_loser = getattr(ctx, "mover_bias", None) == "loser"

        if confirmed_long:
            if vwap_px > 0 and close < vwap_px:
                return None
            if session_open is not None and close < session_open:
                return None
            if is_loser:
                return None

        if confirmed_short:
            if vwap_px > 0 and close > vwap_px:
                return None
            if session_open is not None and close > session_open:
                return None
            if is_gainer:
                return None
        # =============================================================================

        # Institutional Macro Alignment: Never confirm long squeeze breakout when SPY is in confirmed downtrend below VWAP
        if confirmed_long and getattr(ctx, "spy_vwap_bias", None) == "below" and getattr(ctx, "spy_regime", None) == Regime.TREND_DOWN:
            return None
        # Never confirm short squeeze breakdown when SPY is in confirmed uptrend above VWAP (short squeeze danger)
        if confirmed_short and getattr(ctx, "spy_vwap_bias", None) == "above" and getattr(ctx, "spy_regime", None) == Regime.TREND_UP:
            return None

        # Ensure breakout hasn't reversed back inside the band
        if confirmed_long and close < last["bb_mid"]:
            return None
        if confirmed_short and close > last["bb_mid"]:
            return None

        # Breakout Quality & Bull/Bear Trap Filter:
        # Never confirm a breakout on below-average volume (vol_z < 0) or counter-trend candle body
        open_px = float(last.get("open", close))
        if confirmed_long and (vol_z < 0.0 or close < open_px):
            return None
        if confirmed_short and (vol_z < 0.0 or close > open_px):
            return None

        # Anti-chase Overextension Filter:
        # Reject breakouts already extended more than k * ATR from VWAP (climax blowoffs)
        vwap_val = float(last.get("vwap", 0.0))
        max_ext = float(p.get("max_ext_vwap_atr", 2.5) or 2.5)
        if max_ext > 0 and atr > 0 and vwap_val > 0:
            if confirmed_long and (close - vwap_val) / atr > max_ext:
                return None
            if confirmed_short and (vwap_val - close) / atr > max_ext:
                return None

        # Structural VWAP vs EMA20 Trend Filter (with 30 min morning gap grace period)
        # Volatile-regime skip is independent of the trend filter (it was
        # nested inside it, so use_trend_filter=False silently disabled it).
        if ctx.regime == Regime.VOLATILE:
            return None

        if p.get("use_trend_filter", True):
            ema20 = float(last.get("ema20", 0.0))
            vwap = float(last.get("vwap", 0.0))
            if ema20 > 0 and vwap > 0:
                if mins_since_open > 30:
                    structural_uptrend = ema20 > vwap
                    structural_downtrend = ema20 < vwap

                    if confirmed_long and structural_downtrend:
                        return None
                    if confirmed_short and structural_uptrend:
                        return None

            # Skip volatile regime (high false-positive rate for breakouts)

        # VWAP confirmation: breakout must hold the right side of VWAP;
        # shorts additionally need institutional volume (forensic asymmetry).
        if vwap_val > 0:
            if confirmed_long and close < vwap_val:
                return None
            if confirmed_short and (close > vwap_val or vol_z < float(p.get("short_vol_z_min", 1.5))):
                return None

        confidence = min(0.85, 0.55 + 0.08 * max(0.0, vol_z))

        # =============================================================================
        # [MODIFIED 2026-11-19]: High-Margin Profit Floor (>= 3.5%) & Economic Gate (AlphaBot Parity)
        # ORIGINAL INTENT: scale_out_target was strictly 2.0R/2.5R without percentage floor or economic gate.
        # REASON FOR CHANGE: AlphaBot enforces a minimum profit margin floor (min_profit_pct: 0.035) so targets
        # yield >= 3.5% gain, plus min_target_atr: 0.5 to prevent uneconomic churn on sub-ATR spreads.
        # SAFE ROLLBACK: Original signal emission preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if confirmed_long:
        #     is_sound, _ = _entry_location_assessment(symbol, close, vwap_val, atr, OrderSide.BUY, max_stretch_atr=3.5)
        #     if not is_sound:
        #         return None
        #     stop = close - p["atr_stop_mult"] * atr
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_LONG,
        #         confidence=confidence,
        #         strategy=self.name,
        #         reason=f"BB Squeeze breakout up confirmed (vol z {vol_z:.1f})",
        #         price=close,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close + p["reward_risk"] * (close - stop), 4),
        #         trail_stop_dist=round(close - stop, 4),
        #     )
        #
        # if confirmed_short:
        #     is_sound, _ = _entry_location_assessment(symbol, close, vwap_val, atr, OrderSide.SELL, max_stretch_atr=3.5)
        #     if not is_sound:
        #         return None
        #     stop = close + p["atr_stop_mult"] * atr
        #     return Signal(
        #         symbol=symbol,
        #         action=SignalAction.ENTER_SHORT,
        #         confidence=confidence,
        #         strategy=self.name,
        #         reason=f"BB Squeeze breakout down confirmed (vol z {vol_z:.1f})",
        #         price=close,
        #         stop_loss=round(stop, 4),
        #         scale_out_target=round(close - p["reward_risk"] * (stop - close), 4),
        #         trail_stop_dist=round(stop - close, 4),
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if confirmed_long:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap_val, atr, OrderSide.BUY, max_stretch_atr=3.5)
            if not is_sound:
                return None
            stop = close - p["atr_stop_mult"] * atr
            rr = float(p.get("reward_risk", 2.5))
            min_profit_pct = float(p.get("min_profit_pct", 0.035))
            calc_target = close + rr * (close - stop)
            target = max(calc_target, close * (1.0 + min_profit_pct))

            min_t_atr = float(p.get("min_target_atr", 0.5))
            if min_t_atr > 0 and (target - close) < min_t_atr * atr:
                return None

            self._consume_event(symbol, "long")
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=confidence,
                strategy=self.name,
                reason=f"BB Squeeze breakout up confirmed (vol z {vol_z:.1f})",
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(close - stop, 4),
            )

        if confirmed_short:
            is_sound, _ = _entry_location_assessment(symbol, close, vwap_val, atr, OrderSide.SELL, max_stretch_atr=3.5)
            if not is_sound:
                return None
            stop = close + p["atr_stop_mult"] * atr
            rr = float(p.get("reward_risk", 2.5))
            min_profit_pct = float(p.get("min_profit_pct", 0.035))
            calc_target = close - rr * (stop - close)
            target = min(calc_target, close * (1.0 - min_profit_pct))

            min_t_atr = float(p.get("min_target_atr", 0.5))
            if min_t_atr > 0 and (close - target) < min_t_atr * atr:
                return None

            self._consume_event(symbol, "short")
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=confidence,
                strategy=self.name,
                reason=f"BB Squeeze breakout down confirmed (vol z {vol_z:.1f})",
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(stop - close, 4),
            )
        # =============================================================================

        return None
