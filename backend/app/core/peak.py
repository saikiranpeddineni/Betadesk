"""Dynamic peak/trough estimation and momentum-decay harvesting.

No exact peak prediction is possible; this estimates a *zone* where the
move is statistically likely to exhaust, so the bot can bank a tranche
near it and trail the runner instead of round-tripping to a momentum-fade
loss (58 trades, -$6,882 in the Nov-Dec 2026 logs).

Estimated peak = entry +/- min(0.75*ATR scaled by relative volume and
VWAP extension, distance to nearest resistance/support). Strong relative
volume extends the zone; already-extended-from-VWAP entries shrink it.
"""

from __future__ import annotations

import math

import pandas as pd


def _finite(value, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def estimate_peak(price: float, atr: float, bars: pd.DataFrame | None,
                  is_long: bool) -> float | None:
    price, atr = _finite(price), _finite(atr)
    if price <= 0 or atr <= 0:
        return None  # NaN price/atr used to produce a NaN peak target
    reach = 0.75 * atr
    if bars is not None and not bars.empty:
        last = bars.iloc[-1]
        vol_z = _finite(last.get("vol_z"))
        reach *= 1.25 if vol_z >= 1.5 else 1.1 if vol_z >= 0.5 else 0.85 if vol_z < -0.5 else 1.0
        vwap = _finite(last.get("vwap"))
        if vwap > 0:
            ext_atr = abs(price - vwap) / atr
            if ext_atr > 2.0:
                reach *= 0.7   # already stretched: peak is closer
            elif ext_atr > 1.0:
                reach *= 0.85
        # Cap at nearest meaningful resistance/support from recent bars.
        recent = bars.tail(60)
        if is_long and "high" in recent:
            highs = [h for h in (_finite(v) for v in recent["high"]) if h > price]
            if highs:
                reach = min(reach, max(0.3 * atr, min(highs) - price))
        if not is_long and "low" in recent:
            lows = [x for x in (_finite(v) for v in recent["low"]) if 0 < x < price]
            if lows:
                reach = min(reach, max(0.3 * atr, price - max(lows)))
    reach = max(0.3 * atr, min(reach, 1.5 * atr))
    if not math.isfinite(reach) or reach <= 0:
        return None
    out = round(price + reach, 2) if is_long else round(price - reach, 2)
    # Rounding must not erase the target (tiny ATR) or cross zero.
    if out <= 0 or (is_long and out <= price) or (not is_long and out >= price):
        return None
    return out


def momentum_decay_score(bars: pd.DataFrame | None, is_long: bool) -> float:
    """0 (healthy trend) to 1 (exhausted). Harvest winners as this rises.

    Signals: lower highs / higher lows, EMA slope flattening/reversing,
    volume fade after climax, RSI extreme, VWAP extension mean-reversion
    pressure. Each contributes; no single signal forces an exit.
    """
    # Missing/insufficient data is UNKNOWN, not healthy: 0.0 disabled every
    # harvest/scratch guard. Neutral-high 0.5 lets giveback/scratch logic
    # engage without forcing an exhaustion exit on absent evidence.
    if bars is None or len(bars) < 10 or not {"close", "high", "low"}.issubset(bars.columns):
        return 0.5
    score = 0.0
    closes = pd.to_numeric(bars["close"], errors="coerce")
    highs = pd.to_numeric(bars["high"], errors="coerce")
    lows = pd.to_numeric(bars["low"], errors="coerce")
    if closes.tail(10).isna().any() or highs.tail(10).isna().any() or lows.tail(10).isna().any():
        return 0.5  # NaN bars make every decay comparison False = "healthy"
    # Structure: last 5-bar extreme vs prior 5-bar extreme
    if is_long and highs.iloc[-5:].max() < highs.iloc[-10:-5].max():
        score += 0.25
    if not is_long and lows.iloc[-5:].min() > lows.iloc[-10:-5].min():
        score += 0.25
    # EMA slope flattening/reversal
    ema = closes.ewm(span=9, adjust=False).mean()
    slope_now = float(ema.iloc[-1] - ema.iloc[-4])
    slope_prev = float(ema.iloc[-4] - ema.iloc[-7])
    if is_long and slope_prev > 0 and slope_now < 0.3 * slope_prev:
        score += 0.25
    if not is_long and slope_prev < 0 and slope_now > 0.3 * slope_prev:
        score += 0.25
    # Volume fade after participation
    if "volume" in bars:
        vol = pd.to_numeric(bars["volume"], errors="coerce")
        recent_vol = float(vol.iloc[-3:].mean()) if vol.iloc[-3:].notna().any() else float("nan")
        prior_vol = float(vol.iloc[-10:-3].mean()) if vol.iloc[-10:-3].notna().any() else float("nan")
        if prior_vol > 0 and recent_vol < 0.6 * prior_vol:
            score += 0.2
    last = bars.iloc[-1]
    rsi = _finite(last.get("rsi14"), 50.0)
    if (is_long and rsi >= 75) or (not is_long and rsi <= 25):
        score += 0.15
    vwap = _finite(last.get("vwap"))
    atr = _finite(last.get("atr14"))  # str/NaN atr14 must not crash/poison
    if vwap > 0 and atr > 0 and abs(float(closes.iloc[-1]) - vwap) > 2.5 * atr:
        score += 0.15
    return min(1.0, score)


def harvest_action(cur_r: float, peak_r: float, decay: float,
                   age_minutes: float = 0.0, *,
                   giveback_peak_r: float = 0.5, giveback_frac: float = 0.5,
                   decay_harvest: float = 0.75, decay_exit: float = 0.75,
                   scratch_minutes: float = 15.0, scratch_peak_r: float = 0.25,
                   scratch_exit_r: float = -0.30,
                   min_harvest_peak_r: float = 0.0) -> str | None:  # align ParamSet/engine
    """Decide peak-harvest action from R excursion + momentum decay.

    DB evidence: median capture ratio 0.42; 101 trades peaked >=0.5R and
    closed red; 1-5m holds -$13,209 and peak<0.25R trades -$39,964.
    Non-finite inputs return None (let mechanical stops govern).
    Returns "harvest_tranche" (bank part, runner rides), "exit" (thesis
    broken / giveback complete), "scratch" (went nowhere, cut small),
    or None (let it work). Never caps a healthy runner: decay must be
    high before any action fires.
    """
    if not all(math.isfinite(v) for v in (
            cur_r, peak_r, decay, age_minutes, giveback_peak_r, giveback_frac,
            decay_harvest, decay_exit, scratch_minutes, scratch_peak_r, scratch_exit_r,
            min_harvest_peak_r)):
        return None
    decay = max(0.0, min(1.0, decay))
    # Proven runner (peak >=2R, still >=+1R): decay alone must not bank or
    # kill it -- 5-10R tails come from letting these ride the widened
    # trail. Only a deep giveback (<=half the peak) with near-total decay
    # banks a tranche; never a full exit while solidly green.
    if peak_r >= 2.0 and cur_r >= 1.0:
        if decay >= 0.9 and cur_r <= peak_r * 0.5:
            return "harvest_tranche"
        return None
    # Giveback guard: had a real peak, retraced most of it, momentum dying.
    # min_harvest_peak_r (trend_pullback 0.75): decay-banking sub-0.75R
    # peaks manufactured tiny wins vs full-R losses; let those trades
    # reach scale-out or stop instead. Thesis/scratch still apply.
    if peak_r >= max(giveback_peak_r, min_harvest_peak_r) and decay >= 0.5:
        if cur_r <= peak_r * (1.0 - giveback_frac):
            return "harvest_tranche" if cur_r > 0.1 else "exit"
    # Exhaustion harvest: strong profit + momentum clearly decaying.
    if cur_r >= 0.3 and peak_r >= min_harvest_peak_r and decay >= decay_harvest:
        return "harvest_tranche"
    # Thesis break: underwater with momentum gone -- don't ride to full fade.
    if cur_r <= -0.3 and decay >= decay_exit:
        return "exit"
    # Scratch: aged, never showed promise, decaying -- small loss beats fade.
    if age_minutes >= scratch_minutes and peak_r < scratch_peak_r and cur_r <= scratch_exit_r and decay >= 0.5:
        return "scratch"
    return None


def capture_ratio(entry: float, exit_price: float, peak_price: float,
                  is_long: bool) -> float | None:
    """Realized move / maximum favorable move. 1.0 = sold exactly at peak."""
    if is_long:
        mfe, realized = peak_price - entry, exit_price - entry
    else:
        mfe, realized = entry - peak_price, entry - exit_price
    if not math.isfinite(mfe) or not math.isfinite(realized) or mfe <= 0:
        return None
    return round(realized / mfe, 3)
