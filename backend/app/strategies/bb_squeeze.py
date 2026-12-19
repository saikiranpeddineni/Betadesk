"""Bollinger Band Squeeze Strategy.

Enters on volume-confirmed breakouts from low-volatility consolidation
periods (squeezes). Waits for price to break above/below the band edge
during a squeeze, then confirms the move on the next bar.
"""

from __future__ import annotations

import math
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
        # Scale-outs/runners are the profitable exit shape in the DB, so bank
        # at 1.5R (long) / earlier for shorts and let the runner trail,
        # instead of holding the whole position for a 2.5R target.
        "reward_risk": 1.5,
        "short_reward_risk": 1.0,  # bb shorts -$1,826: bank sooner
        # No % profit floor: 3.5% on top of a 2-ATR stop demanded targets
        # incoherent with the stop geometry and starved scale-outs.
        "min_profit_pct": 0.0,
        "volatile_derisk": 0.5,    # VOLATILE regime scales size, never vetoes
        "short_base_derisk": 0.45,  # shorts start derisked, alignment raises it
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
        self._vwap_fade_bar: dict[str, object] = {}
        self._traded: set[tuple[str, object]] = set()

    def reset(self) -> None:
        self._events.clear()
        self._vwap_fade_count.clear()
        self._vwap_fade_bar.clear()
        self._traded.clear()

    def _set_event(self, symbol: str, side: str, event_ts, bar_idx: int) -> None:
        if symbol not in self._events:
            self._events[symbol] = {}
        existing = self._events[symbol].get(side)
        # A confirmation bar that itself re-crosses the (moved) band must
        # not overwrite the pending event and reset its clock to elapsed=0,
        # which silently delayed/lost the confirmation. Keep the earliest
        # pending event; only an already-emitted event may be replaced by
        # a fresh breakout.
        if existing is not None and not existing.get("emitted"):
            return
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
            # =============================================================================
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Exit
            # ORIGINAL INTENT: Hardcoded time(15, 55) missed NYSE 13:00 ET early closes.
            # REASON FOR CHANGE: Flatten at 12:55 ET on early closes and 15:55 ET on regular days.
            # SAFE ROLLBACK: Restore `if now_time >= time(15, 55):` below.
            # [PREVIOUS CODE - PRESERVED]:
            # if now_time >= time(15, 55):
            #     return Signal(
            #         symbol=symbol,
            #         action=SignalAction.EXIT,
            #         confidence=1.0,
            #         strategy=self.name,
            #         reason="End of day exit (15:55 ET)",
            #         price=float(last["close"]),
            #     )
            # [NEW CODE]:
            if self.is_eod_bar(df.index[-1]):
                return Signal(
                    symbol=symbol,
                    action=SignalAction.EXIT,
                    confidence=1.0,
                    strategy=self.name,
                    reason="End of day exit",
                    price=float(last["close"]),
                )
            # =============================================================================

            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            close_px = float(last["close"])
            atr_val = float(last["atr14"]) if pd.notna(last.get("atr14")) else close_px * 0.01
            profit_dist = (close_px - entry_px) if ctx.position.qty > 0 else (entry_px - close_px)
            # Peak-based runner recognition: trail_high is the favorable
            # watermark (low for shorts), so a runner that already banked /
            # expanded stays a runner even after retracing toward entry.
            peak_px = getattr(ctx.position, "trail_high", None)
            peak_dist = profit_dist
            if peak_px is not None:
                peak_dist = max(peak_dist, (float(peak_px) - entry_px)
                                if ctx.position.qty > 0 else (entry_px - float(peak_px)))
            has_runner = (
                (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99)
                or bool(getattr(ctx.position, "partial_exit_hit", False))
                or (peak_dist >= 1.20 * atr_val)
            )
            if has_runner:
                # Fade evidence from before the runner phase must not carry
                # over and kill the runner on a later dip.
                self._vwap_fade_count[symbol] = 0
                self._vwap_fade_bar.pop(symbol, None)

            # Once expanded into a runner or scaled out, do NOT kill on 1-min VWAP dips --
            # let the engine's dynamic profit ladder and trailing stop manage the multi-R runner!
            if not has_runner:
                opened_at = getattr(ctx.position, "opened_at", None)
                trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0

                if trade_age_mins >= 5.0:
                    close_px = float(last["close"])
                    vwap = float(last["vwap"]) if pd.notna(last.get("vwap")) else close_px
                    atr_val = float(last["atr14"]) if pd.notna(last.get("atr14")) else close_px * 0.01

                    # Count fade evidence once per bar: re-evaluating the
                    # same closed bar (poll/retry) must not manufacture
                    # the second confirming bar and exit on one print.
                    bar_ts = df.index[-1]
                    if self._vwap_fade_bar.get(symbol) != bar_ts:
                        self._vwap_fade_bar[symbol] = bar_ts
                        fade = (
                            math.isfinite(close_px) and math.isfinite(vwap)
                            and math.isfinite(atr_val) and atr_val > 0
                            and ((ctx.position.qty > 0 and close_px < (vwap - 0.5 * atr_val))
                                 or (ctx.position.qty < 0 and close_px > (vwap + 0.5 * atr_val)))
                        )
                        if fade:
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
                    self._vwap_fade_bar.pop(symbol, None)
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
        self._vwap_fade_bar.pop(symbol, None)
        today = now_et.date()
        if not self._entry_allowed(ctx, symbol, today):
            return None
        # =============================================================================

        # Midday chop (11:45-12:45 ET) derisks in _candidate when
        # block_lunch is enabled; it no longer vetoes.
        minute_of_day = now_et.hour * 60 + now_et.minute

        # A lookback below ~5 makes the minimum percentile rank
        # 1/(lb+1) exceed the squeeze threshold, so no squeeze could
        # ever register; clamp degenerate payloads instead of going dark.
        lb = max(5, int(p["width_percentile_lookback"]))
        if len(df) < 25:
            return None

        prev = df.iloc[-2]
        needed = ("bb_width", "bb_upper", "bb_lower", "bb_mid", "vol_z", "atr14")
        if any(pd.isna(last.get(c)) for c in needed) or any(pd.isna(prev.get(c)) for c in ("bb_upper", "bb_lower")):
            return None

        close = float(last["close"])
        vol_z = float(last["vol_z"])
        atr = float(last["atr14"])
        # NaN close / inf ATR previously sailed through (NaN comparisons
        # are False) and emitted a Signal with NaN/inf stop and target.
        if not (math.isfinite(close) and close > 0 and math.isfinite(vol_z)
                and math.isfinite(atr) and atr > 0):
            return None

        current_ts = df.index[-1]
        window = max(1, int(p.get("event_window_bars", EVENT_WINDOW_BARS)))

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

        vwap_px = float(last.get("vwap", 0.0) or 0.0)
        # Session open = first bar of *today* (ET); df.iloc[0] can be a prior
        # session in the engine's rolling window.
        session_open = None
        if "open" in df.columns and len(df) > 0:
            try:
                from app.strategies.events import rth_session_bars as _rth
                _today_rth, _ = _rth(df)
                session_open = float(_today_rth["open"].iloc[0]) if not _today_rth.empty else None
            except Exception:
                session_open = float(df["open"].iloc[0])
        is_gainer = getattr(ctx, "mover_bias", None) == "gainer"
        is_loser = getattr(ctx, "mover_bias", None) == "loser"
        spy_bias = getattr(ctx, "spy_vwap_bias", None)
        spy_regime = getattr(ctx, "spy_regime", None)
        open_px = float(last.get("open", close))
        if not math.isfinite(open_px):
            open_px = close
        ema20 = float(last.get("ema20", 0.0) or 0.0)
        if not math.isfinite(ema20):
            ema20 = 0.0

        # No-halt policy: mover / SPY / session-open / VWAP / structural /
        # acceptance disagreements derisk via dynamic_size_multiplier
        # instead of vetoing. Both confirmed sides are evaluated and the
        # better-scoring valid candidate wins (a failed long no longer
        # burns a valid short, and vice versa).
        def _candidate(side: str) -> tuple[float, Signal] | None:
            is_long = side == "long"
            mult = 1.0
            notes: list[str] = []

            if ctx.regime == Regime.VOLATILE:
                mult *= float(p.get("volatile_derisk", 0.5))
                notes.append("volatile")
            if p.get("block_lunch", False) and (11 * 60 + 45) <= minute_of_day < (12 * 60 + 45):
                mult *= 0.6
                notes.append("lunch")

            # Acceptance: holding beyond the band = full size; retraced
            # back inside the band = 0.4x; through the mid = weaker still.
            if is_long:
                if close >= float(last["bb_upper"]):
                    acceptance = 1.0
                elif close >= float(last["bb_mid"]):
                    acceptance = 0.4
                else:
                    acceptance = 0.3
            else:
                if close <= float(last["bb_lower"]):
                    acceptance = 1.0
                elif close <= float(last["bb_mid"]):
                    acceptance = 0.4
                else:
                    acceptance = 0.3
            mult *= acceptance
            if acceptance < 1.0:
                notes.append(f"acceptance{acceptance:.1f}")

            # VWAP / session-open side (formerly hard returns).
            if vwap_px > 0 and ((is_long and close < vwap_px) or (not is_long and close > vwap_px)):
                mult *= 0.6
                notes.append("counter-vwap")
            if session_open is not None and (
                    (is_long and close < session_open) or (not is_long and close > session_open)):
                mult *= 0.65
                notes.append("counter-open")
            # Mover bias against the trade.
            if (is_long and is_loser) or (not is_long and is_gainer):
                mult *= 0.6
                notes.append("counter-mover")
            # SPY macro against the trade.
            if is_long and spy_bias == "below" and spy_regime == Regime.TREND_DOWN:
                mult *= 0.55
                notes.append("spy-down")
            if not is_long and spy_bias == "above" and spy_regime == Regime.TREND_UP:
                mult *= 0.55
                notes.append("spy-up")
            # Structural EMA20 vs VWAP (30-min morning grace kept).
            if p.get("use_trend_filter", True) and ema20 > 0 and vwap_px > 0 \
                    and mins_since_open > 30 \
                    and ((is_long and ema20 < vwap_px) or (not is_long and ema20 > vwap_px)):
                mult *= 0.7
                notes.append("counter-structure")
            # Confirmation-bar quality: dead volume / counter candle.
            if vol_z < 0.0:
                mult *= max(0.4, 0.7 + 0.15 * vol_z)
                notes.append("low-vol")
            if (is_long and close < open_px) or (not is_long and close > open_px):
                mult *= 0.7
                notes.append("counter-candle")
            # Shorts need institutional volume; shortfall derisks in
            # proportion instead of vetoing.
            if not is_long:
                short_min = float(p.get("short_vol_z_min", 1.5))
                if vol_z < short_min:
                    mult *= max(0.4, 0.55 + 0.45 * max(0.0, vol_z) / max(short_min, 1e-9))
                    notes.append("short-vol")
            # Anti-chase overextension: inverse derisk beyond the cap.
            max_ext = float(p.get("max_ext_vwap_atr", 2.5) or 2.5)
            if max_ext > 0 and atr > 0 and vwap_px > 0:
                ext = ((close - vwap_px) if is_long else (vwap_px - close)) / atr
                if ext > max_ext:
                    mult *= max(0.35, max_ext / ext)
                    notes.append("extended")
            # Entry-location stretch: derisk, except unverifiable data
            # (missing/non-finite VWAP) which stays fail-closed.
            # NaN VWAP: `nan <= 0` is False, so the old check let a
            # missing VWAP through as a mere stretch derisk despite the
            # fail-closed intent above.
            if not math.isfinite(vwap_px) or vwap_px <= 0:
                return None
            is_sound, _ = _entry_location_assessment(
                symbol, close, vwap_px, atr,
                OrderSide.BUY if is_long else OrderSide.SELL, max_stretch_atr=3.5)
            if not is_sound:
                mult *= 0.4
                notes.append("stretch")

            if is_long:
                stop = close - float(p["atr_stop_mult"]) * atr
                risk = close - stop
                rr = float(p.get("reward_risk", 1.5))
                target = max(close + rr * risk,
                             close * (1.0 + float(p.get("min_profit_pct", 0.0))))
            else:
                stop = close + float(p["atr_stop_mult"]) * atr
                risk = stop - close
                rr = float(p.get("short_reward_risk", 1.0))
                target = min(close - rr * risk,
                             close * (1.0 - float(p.get("min_profit_pct", 0.0))))
            if risk <= 0:
                return None
            min_t_atr = float(p.get("min_target_atr", 0.5))
            if min_t_atr > 0 and abs(target - close) < min_t_atr * atr:
                return None

            if not is_long:
                # DB asymmetry (shorts -$1,826 vs longs +$1,094): start at
                # ~0.45x and earn size back only with macro alignment.
                aligned = float(p.get("short_base_derisk", 0.45))
                if spy_bias == "below":
                    aligned += 0.15
                if spy_regime == Regime.TREND_DOWN:
                    aligned += 0.10
                if is_loser:
                    aligned += 0.10
                if vol_z >= float(p.get("short_vol_z_min", 1.5)):
                    aligned += 0.10
                mult *= min(0.90, aligned)
                notes.append(f"short-base{aligned:.2f}")

            # Late-day taper: less time for a squeeze to expand before the
            # EOD flatten, so size decays after 14:30 ET toward 0.4x.
            if minute_of_day > 14 * 60 + 30:
                frac = min(1.0, (minute_of_day - (14 * 60 + 30)) / 85.0)
                mult *= 1.0 - 0.6 * frac
                notes.append("late-day")

            mult = max(0.15, min(1.0, mult))
            confidence = min(0.85, 0.55 + 0.08 * max(0.0, vol_z))
            if acceptance < 1.0:
                confidence *= 0.85
            sig = Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG if is_long else SignalAction.ENTER_SHORT,
                confidence=round(confidence, 4),
                strategy=self.name,
                reason=(f"BB Squeeze breakout {'up' if is_long else 'down'} confirmed "
                        f"(vol z {vol_z:.1f}, size x{mult:.2f}"
                        + (f", {','.join(notes)}" if notes else "") + ")"),
                price=close,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(risk, 4),
                dynamic_size_multiplier=round(mult, 4),
            )
            return confidence * mult, sig

        candidates = []
        if confirmed_long:
            cand = _candidate("long")
            if cand is not None:
                candidates.append(("long", cand))
        if confirmed_short:
            cand = _candidate("short")
            if cand is not None:
                candidates.append(("short", cand))
        if not candidates:
            return None
        side, (_, sig) = max(candidates, key=lambda item: item[1][0])
        self._consume_event(symbol, side)
        return sig
