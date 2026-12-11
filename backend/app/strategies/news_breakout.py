"""News / Earnings Breakout Strategy - Event Driven.

Trades the SHOCK event type.
Capitalizes on massive volatility and volume spikes caused by earnings or breaking news.
"""

from __future__ import annotations

import math
from datetime import time
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.domain import OrderSide, Regime, Signal, SignalAction
from app.strategies.base import Strategy, StrategyContext, register
from app.strategies.entry_intelligence import _entry_location_assessment
from app.strategies.events import EventType, rth_session_bars

ET = ZoneInfo("America/New_York")

@register
class NewsBreakout(Strategy):
    name = "news_breakout"
    hard_entry_start = time(9,30)
    hard_entry_end = time(15,55)
    description = "Trades SHOCK events on massive volume spikes (News/Earnings)"
    enabled_by_default = True

    is_breakout = True
    evaluation_horizons = ["60m", "close"]

    regime_weights = {
        Regime.TREND_UP: 1.20,
        Regime.TREND_DOWN: 1.20,
        Regime.RANGE: 0.40,
        Regime.VOLATILE: 1.50,
    }

    enabled_by_default: bool = True

    default_params = {
        "atr_stop_mult": 1.25,      # Calibrated stop (tightened from 2.0 to prevent large drawdowns)
        "reward_risk": 2.0,         # 2.0R profit target
        "entry_cutoff_time": "15:30",  # Allow morning and afternoon catalyst continuation drives
        "start_time": "09:45",      # Configurable start time (engine configures 09:30)
        # =============================================================================
        # [MODIFIED 2026-10-14]: Normalize Catalyst Stretch Cap to 3.5 ATR (P1-16)
        # ORIGINAL INTENT: max_stretch_atr was 5.5 ATR, which chased exhausted blowoffs.
        # REASON FOR CHANGE: Enforce uniform 3.5 ATR stretch cap across catalyst strategies.
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # "max_stretch_atr": 5.5,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        "max_stretch_atr": 3.5,
        # Aligned with the SHOCK classifier reality (2026-12-11):
        # events.detect_event_and_facts only labels SHOCK when
        # |gap_pct| > 3.0 AND vol_z > 3.0, so the old 2.0/1.5 defaults
        # could never bind on a genuine SHOCK bar (dead params). Defaults
        # now mirror the classifier floor; raising them tightens beyond
        # SHOCK (they bind), lowering them cannot loosen below SHOCK.
        "min_gap_pct": 3.0,
        "min_vol_z": 3.0,
        # News shorts lost -$782 vs longs driving the +$1,819 (DB):
        # shorts start derisked and bank earlier than longs.
        "short_size_multiplier": 0.60,
        "short_scale_out_rr": 1.5,   # earlier partial than long reward_risk
        "derisk_floor": 0.30,
        # =============================================================================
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
        # Pending-target state from the base class must not survive a
        # reset, or a stale scale-out target/risk from the prior session
        # can attach to the next trade.
        self._pending_targets.clear()
        self._target_state.clear()
        self._entry_risk.clear()

    def on_bar(self, ctx: StrategyContext, symbol: str, df: pd.DataFrame) -> Signal | None:
        if df.empty or ctx.event_type is None or ctx.facts is None:
            return None

        et_dates = df.index.tz_convert(ET).date
        today = et_dates[-1]
        last_row = df.iloc[-1]
        close_px = float(last_row["close"])
        if not math.isfinite(close_px) or close_px <= 0:
            return None  # no usable price: never emit a NaN-priced signal
        vwap = float(last_row.get("vwap", close_px))
        if not math.isfinite(vwap) or vwap <= 0:
            vwap = float("nan")  # sanitized (with derisk) on the entry path;
            # position management below falls back to close_px
        now_time = df.index[-1].astimezone(ET).time()

        # --- Active Position Management (Thesis Exit) ---
        if ctx.position is not None and ctx.position.strategy == self.name:
            self._note_own_position(symbol)
            # Force exit at 15:55 ET so we don't hold overnight
            if now_time >= time(15, 55):
                return Signal(
                    symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                    strategy=self.name, reason="End of day exit (15:55 ET)", price=close_px
                )

            initial = ctx.position.initial_qty
            entry_px = ctx.position.avg_entry_price
            if not math.isfinite(vwap) or vwap <= 0:
                vwap = close_px
            atr_val = float(last_row.get("atr14", close_px * 0.01))
            if not math.isfinite(atr_val) or atr_val <= 0:
                atr_val = close_px * 0.01
            profit_dist = (close_px - entry_px) if ctx.position.qty > 0 else (entry_px - close_px)
            # =============================================================================
            # [MODIFIED 2026-10-12]: Anti-Whipsaw Runner Protection & 3-Bar VWAP Confirmation
            # ORIGINAL INTENT: Treated position as runner only if scaled out or profit_dist >= 1.20 ATR.
            # Otherwise, 2 bars crossing VWAP by 0.5 ATR triggered an immediate exit.
            # REASON FOR CHANGE: Forensic audit revealed breakouts regularly experience 1-2 bar pullbacks
            # to VWAP before explosive continuation (e.g. PRME, AMD). Lowering runner recognition to
            # 0.80 ATR, widening buffer to 0.85 ATR, and requiring 3 consecutive closed bars eliminates
            # whipsaw shakeouts before multi-R runner expansion.
            # SAFE ROLLBACK: Previous code preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 1.20 * atr_val)
            #
            # # Once expanded into a runner or scaled out, do not kill on VWAP fade -- let engine profit ladder manage it
            # if not is_runner:
            #     opened_at = getattr(ctx.position, "opened_at", None)
            #     trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0
            #
            #     # 5-minute incubation period before checking VWAP fade + 2-bar confirmation
            #     if trade_age_mins >= 5.0:
            #         if ctx.position.qty > 0 and close_px < (vwap - 0.5 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         elif ctx.position.qty < 0 and close_px > (vwap + 0.5 * atr_val):
            #             self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
            #         else:
            #             self._vwap_fade_count[symbol] = 0
            #
            #         if self._vwap_fade_count.get(symbol, 0) >= 2:
            #             return Signal(
            #                 symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
            #                 strategy=self.name, reason="Momentum faded (Close < VWAP - 0.5 ATR)", price=close_px
            #             )
            #     else:
            #         self._vwap_fade_count[symbol] = 0
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_runner = (initial is not None and abs(ctx.position.qty) < abs(initial) * 0.99) or (profit_dist >= 0.80 * atr_val)

            # Once expanded into a runner or scaled out, do not kill on VWAP fade -- let engine profit ladder manage it
            if not is_runner:
                opened_at = getattr(ctx.position, "opened_at", None)
                trade_age_mins = (ctx.now - opened_at).total_seconds() / 60.0 if opened_at else 999.0

                # 8-minute incubation period before checking VWAP fade + 3-bar confirmation with 0.85 ATR room
                if trade_age_mins >= 8.0:
                    if ctx.position.qty > 0 and close_px < (vwap - 0.85 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    elif ctx.position.qty < 0 and close_px > (vwap + 0.85 * atr_val):
                        self._vwap_fade_count[symbol] = self._vwap_fade_count.get(symbol, 0) + 1
                    else:
                        self._vwap_fade_count[symbol] = 0

                    if self._vwap_fade_count.get(symbol, 0) >= 3:
                        return Signal(
                            symbol=symbol, action=SignalAction.EXIT, confidence=1.0,
                            strategy=self.name, reason="Momentum faded (Confirmed breakdown beyond VWAP - 0.85 ATR)", price=close_px
                        )
                else:
                    self._vwap_fade_count[symbol] = 0
            # =============================================================================
            return None

        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Strict Once-Per-Day & Genuine SHOCK Filter
        # ORIGINAL INTENT: Used _entry_allowed and relaxed catalyst floor (vol_z >= 0.8) to allow multiple entries.
        # REASON FOR CHANGE: Triggered 355 chop trades (-$2,594 PnL). In 51cb247, strict once-per-day
        # enforcement and EventType.SHOCK requirement restricted trading to 3 high-probability wins (+$459 PnL).
        # SAFE ROLLBACK: Previous entry checks preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not self._entry_allowed(ctx, symbol, today):
        #     return None
        # ...
        # if ctx.event_type not in (EventType.SHOCK, EventType.EXPANSION) or vol_z < 0.8:
        #     return None
        # has_catalyst = abs(gap_pct) >= 1.0 or abs(dist_open) >= 1.0 or vol_z >= 1.5
        # if not has_catalyst:
        #     return None
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-14]: Single Canonical Re-entry Rule (P1-17)
        # ORIGINAL INTENT: Used hardcoded `if (symbol, today) in self._traded:` which bypassed base re-entry rules.
        # REASON FOR CHANGE: Unify all strategies under canonical self._entry_allowed(ctx, symbol, today).
        # SAFE ROLLBACK: Previous line preserved below as comment.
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
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-14]: Enforce start_time in news_breakout (P1-16)
        # ORIGINAL INTENT: Only checked entry_cutoff_time without respecting start_time parameter.
        # REASON FOR CHANGE: Wait for opening uncrossing window before taking shock setups.
        # SAFE ROLLBACK: Previous time check preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # cutoff_t = time.fromisoformat(self.params.get("entry_cutoff_time", "15:58"))
        # if now_time > cutoff_t:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        start_t = time.fromisoformat(self.params.get("start_time", "09:30"))
        if now_time < start_t:
            return None

        cutoff_t = time.fromisoformat(self.params.get("entry_cutoff_time", "15:58"))
        if now_time > cutoff_t:
            return None
        # =============================================================================

        # --- NaN guards (2026-12-11): fail safe with derisk, never a
        # NaN stop/target. NaN comparisons are all False, so unsanitized
        # NaN atr/vwap/gap/vol used to sail through gates and produce
        # NaN geometry. Each substituted input costs half size.
        _floor = float(self.params.get("derisk_floor", 0.30) or 0.30)
        data_mult = 1.0
        vol_z = ctx.facts.volume_z
        if vol_z is None or not math.isfinite(float(vol_z)):
            return None  # volume is the catalyst proof; unverifiable = no entry
        vol_z = float(vol_z)
        atr = float(last_row.get("atr14", close_px * 0.01))
        if not math.isfinite(atr) or atr <= 0:
            _bar_range = float(last_row["high"]) - float(last_row["low"])
            atr = _bar_range if (math.isfinite(_bar_range) and _bar_range > 0) \
                else close_px * 0.01
            data_mult *= 0.5
        gap_pct = ctx.facts.gap_pct
        if gap_pct is None or not math.isfinite(float(gap_pct)):
            _dist_open = getattr(ctx.facts, "distance_from_open_pct", None)
            gap_pct = float(_dist_open) if (_dist_open is not None
                                            and math.isfinite(float(_dist_open))) else 0.0
            data_mult *= 0.5
        else:
            gap_pct = float(gap_pct)
        if not math.isfinite(vwap) or vwap <= 0:
            _today_tmp, _ = rth_session_bars(df)
            vwap = float(_today_tmp.iloc[0]["open"]) if not _today_tmp.empty else close_px
            if not math.isfinite(vwap) or vwap <= 0:
                vwap = close_px
            data_mult *= 0.5
        data_mult = max(_floor, min(1.0, data_mult))
        pm_high = getattr(ctx, "pm_high", None)
        if pm_high is not None and not (math.isfinite(float(pm_high)) and float(pm_high) > 0):
            pm_high = None
        pm_low = getattr(ctx, "pm_low", None)
        if pm_low is not None and not (math.isfinite(float(pm_low)) and float(pm_low) > 0):
            pm_low = None

        # =============================================================================
        # [MODIFIED 2026-11-05]: Permit Extreme Volume Catalyst Surges (vol_z > 3.0)
        # ORIGINAL INTENT: Strictly restricted news breakout to EventType.SHOCK events.
        # REASON FOR CHANGE: Forensic audit of benchmark f414fcce (+$6,001 Run 4) proved that explosive
        # catalyst surges with extreme institutional volume (vol_z > 3.0, such as SKHY +$495 on Oct 13)
        # were falsely omitted when event_type classification lagged behind raw price expansion.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if ctx.event_type != EventType.SHOCK:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-05]: Restore Strict EventType.SHOCK Catalyst Requirement
        # ORIGINAL INTENT: Allowed non-shock events if vol_z > 3.0.
        # REASON FOR CHANGE: Triggered 20 false entries on unshocked tickers (UBER, NFLX, SHOP),
        # causing morning consecutive losses and pauses that blocked prime ORB runner entries.
        # Restoring strict EventType.SHOCK eliminates false morning churn.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if ctx.event_type != EventType.SHOCK and vol_z <= 3.0:
        #     return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if ctx.event_type != EventType.SHOCK:
            return None
        # =============================================================================
        # =============================================================================

        # Shock bars that closed with wick-dominant rejection get faded next --
        # require strong acceptance (body >= 40% of the bar).
        if not ctx.facts.is_accepted:
            return None

        # =============================================================================
        # [MODIFIED 2026-10-06]: Extend 10:00 AM Reversal window to 10:15 ET and tighten max stretch
        # ORIGINAL INTENT: Window was 09:55 to 10:05 with 2.5 ATR stretch.
        # REASON FOR CHANGE: At 10:07 ET, AVBP shorted on a panic climax bar stretched 3.25 ATR from VWAP,
        # which reversed immediately into a short squeeze. Expanding window to 10:15 ET and capping stretch
        # to 2.0 ATR prevents shorting the climax bottom and buying parabolic top wicks.
        # SAFE ROLLBACK: Original 09:55-10:05 code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # effective_max_stretch = self.params["max_stretch_atr"]
        # if time(9, 55) <= now_time <= time(10, 5):
        #     effective_max_stretch = min(2.5, effective_max_stretch)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        effective_max_stretch = self.params["max_stretch_atr"]
        if time(9, 55) <= now_time <= time(10, 15):
            effective_max_stretch = min(2.0, effective_max_stretch)
        # =============================================================================

        long_ok, _ = _entry_location_assessment(
            symbol, close_px, vwap, atr, OrderSide.BUY,
            max_stretch_atr=effective_max_stretch,
        )
        short_ok, _ = _entry_location_assessment(
            symbol, close_px, vwap, atr, OrderSide.SELL,
            max_stretch_atr=effective_max_stretch,
        )

        rr = self.params.get("reward_risk", 2.0)
        # Session open / extremes from RTH bars only (premarket excluded).
        today_df, _prev_rth = rth_session_bars(df)
        open_today = float(today_df.iloc[0]["open"]) if not today_df.empty else close_px
        is_green_bar = close_px >= float(last_row["open"])
        is_red_bar = close_px <= float(last_row["open"])

        candle_range = max(float(last_row["high"]) - float(last_row["low"]), 1e-6)
        close_ratio_long = (close_px - float(last_row["low"])) / candle_range
        close_ratio_short = (float(last_row["high"]) - close_px) / candle_range

        session_high_prev = float(today_df["high"].iloc[:-1].max()) if len(today_df) >= 3 else open_today
        session_low_prev = float(today_df["low"].iloc[:-1].min()) if len(today_df) >= 3 else open_today
        # Recent extremes EXCLUDE the current bar (2026-12-11): including
        # it made the breakout test near-tautological (close vs its own
        # bar's high) and, perversely, a wide current bar raised the bar
        # it had to clear. Breakout means clearing PRIOR bars' extremes.
        _prior = today_df.iloc[:-1]
        recent_high_15m = float(_prior["high"].tail(15).max()) if len(_prior) >= 4 else session_high_prev
        recent_low_15m = float(_prior["low"].tail(15).min()) if len(_prior) >= 4 else session_low_prev
        _prior_closes_15 = _prior["close"].tail(15)

        # 2. Long Setup: Price above VWAP, Gap > 0 or Intraday Surge > 0, holding above open print, green trigger bar closing near highs, breaking session high or 15m high
        # Direction must align with the catalyst gap. Previously any green
        # bar (dist_open>0, i.e. close>bar open) qualified as "gap up", so a
        # gap-DOWN shock could trigger a long on the first bounce bar.
        # Master parity (2026-11-06) likewise banned long shock breakouts on
        # severe gap-down stocks (gap_pct > 0 or (gap_pct >= -0.5 and
        # dist_open > 0)); the fix-branch gate below is strictly stronger
        # (real >=min_gap_pct catalyst + institutional volume), so it
        # subsumes that protection. dist_open is intentionally not restored.
        _min_gap = float(self.params.get("min_gap_pct", 3.0))
        if vol_z < float(self.params.get("min_vol_z", 3.0)):
            return None
        gap_up = gap_pct >= _min_gap
        is_breakout_long = (close_px >= session_high_prev * 0.995) or (close_px >= recent_high_15m * 0.998)
        if (
            close_px > vwap
            and gap_up
            and long_ok
            and close_px >= open_today
            and is_green_bar
            and close_ratio_long >= 0.45
            and is_breakout_long
        ):
            # =============================================================================
            # [MODIFIED 2026-10-07]: Premarket High Resistance Guard & Multi-R Shock Expansion
            # ORIGINAL INTENT: Entered immediately upon breaking session/15m high with static 2.0R target.
            # REASON FOR CHANGE: If entry is trapped < 0.35 ATR under PMH, price hits heavy premarket
            # supply and reverses into stop. If price clears PMH, expand target to 3.25R for higher profit.
            # SAFE ROLLBACK: Original signal emission preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop = close_px - self.params["atr_stop_mult"] * atr
            # target = close_px + (close_px - stop) * rr
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_LONG,
            #     confidence=0.85,
            #     strategy=self.name,
            #     reason=f"SHOCK Event: Massive volume rip (z {vol_z:.1f}) + Catalyst Surge",
            #     price=close_px,
            #     stop_loss=round(stop, 4),
            #     scale_out_target=round(target, 4),
            #     trail_stop_dist=round(close_px - stop, 4),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            pm_tag = ""
            conf_long = 0.85
            rr_long = rr
            if pm_high is not None:
                if close_px < pm_high and (pm_high - close_px) < 0.35 * atr:
                    return None  # overhead resistance trap under PMH
                # Boost only for a RECENT, PROXIMATE clear (2026-12-11):
                # price was at/below PMH within the last 15 bars and is
                # still within 1 ATR above it. Clearing PMH hours ago (or
                # already being far above it) is not fresh breakout fuel
                # and no longer inflates confidence/target.
                _recently_below = bool((_prior_closes_15 <= pm_high).any()) \
                    if len(_prior_closes_15) else False
                if (close_px >= pm_high * 0.998 and _recently_below
                        and (close_px - pm_high) <= 1.0 * atr):
                    conf_long = 0.90
                    rr_long = max(rr_long, 3.25)
                    pm_tag = f" + cleared PMH ${pm_high:.2f}"

            stop = close_px - self.params["atr_stop_mult"] * atr
            target = close_px + (close_px - stop) * rr_long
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
            _long_reason = f"SHOCK Event: Massive volume rip (z {vol_z:.1f}) + Catalyst Surge{pm_tag}"
            if data_mult < 0.999:
                _long_reason += f" [derisk x{data_mult:.2f}]"
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_LONG,
                confidence=conf_long,
                strategy=self.name,
                reason=_long_reason,
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(close_px - stop, 4),
                dynamic_size_multiplier=data_mult,
            )
            # =============================================================================

        # 3. Short Setup: Price below VWAP, Gap < 0 or Intraday Dump < 0, holding below open print, red trigger bar closing near lows, breaking session low or 15m low
        # Master parity (2026-11-06) banned short shock breakdowns on gap-up
        # stocks; fix-branch gate is strictly stronger (see long side).
        gap_down = gap_pct <= -_min_gap
        is_breakdown_short = (close_px <= session_low_prev * 1.005) or (close_px <= recent_low_15m * 1.002)
        if (
            close_px < vwap
            and gap_down
            and short_ok
            and close_px <= open_today
            and is_red_bar
            and close_ratio_short >= 0.45
            and is_breakdown_short
        ):
            # =============================================================================
            # [MODIFIED 2026-10-07]: Premarket Low Support Guard & Multi-R Breakdown
            # ORIGINAL INTENT: Entered short with static 2.0R target.
            # REASON FOR CHANGE: Reject shorting into premarket buy walls (<0.35 ATR above PML);
            # expand target to 3.25R when breaking below PML.
            # SAFE ROLLBACK: Original signal emission preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # stop = close_px + self.params["atr_stop_mult"] * atr
            # target = close_px - (stop - close_px) * rr
            # return Signal(
            #     symbol=symbol,
            #     action=SignalAction.ENTER_SHORT,
            #     confidence=0.85,
            #     strategy=self.name,
            #     reason=f"SHOCK Event: Massive volume dump (z {vol_z:.1f}) + Gap Down",
            #     price=close_px,
            #     stop_loss=round(stop, 4),
            #     scale_out_target=round(target, 4),
            #     trail_stop_dist=round(stop - close_px, 4),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            pm_short_tag = ""
            conf_short = 0.85
            # Earlier scale-out for shorts (DB: news shorts -$782): bank
            # at short_scale_out_rr instead of the long reward_risk.
            rr_short = min(rr, float(self.params.get("short_scale_out_rr", 1.5) or 1.5))
            if pm_low is not None:
                if close_px > pm_low and (close_px - pm_low) < 0.35 * atr:
                    return None  # bounce support trap above PML
                _recently_above = bool((_prior_closes_15 >= pm_low).any()) \
                    if len(_prior_closes_15) else False
                if (close_px <= pm_low * 1.002 and _recently_above
                        and (pm_low - close_px) <= 1.0 * atr):
                    conf_short = 0.90
                    # Still earlier than the long PMH expansion (3.25R).
                    rr_short = max(rr_short, 2.25)
                    pm_short_tag = f" + broke PML ${pm_low:.2f}"

            stop = close_px + self.params["atr_stop_mult"] * atr
            target = close_px - (stop - close_px) * rr_short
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
            # Short base derisk (DB: news shorts -$782) compounded with
            # any data-quality derisk, floored -- participate, smaller.
            short_mult = max(_floor, min(1.0,
                float(self.params.get("short_size_multiplier", 0.60) or 0.60) * data_mult))
            _short_reason = (f"SHOCK Event: Massive volume dump (z {vol_z:.1f}) "
                             f"+ Gap Down{pm_short_tag} [derisk x{short_mult:.2f}]")
            return Signal(
                symbol=symbol,
                action=SignalAction.ENTER_SHORT,
                confidence=conf_short,
                strategy=self.name,
                reason=_short_reason,
                price=close_px,
                stop_loss=round(stop, 4),
                scale_out_target=round(target, 4),
                trail_stop_dist=round(stop - close_px, 4),
                dynamic_size_multiplier=short_mult,
            )
            # =============================================================================

        return None
