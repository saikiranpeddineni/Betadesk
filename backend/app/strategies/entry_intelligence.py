import logging
import math

from app.core.domain import OrderSide

log = logging.getLogger(__name__)

# No-halt floor shared with the pipeline / risk manager: a derisked entry
# still participates, it just trades smaller.
DERISK_FLOOR = 0.30


def _fade_stretch_multiplier(
    price: float,
    vwap: float | None,
    effective_atr: float | None,
    side: OrderSide,
    *,
    soft_stretch_atr: float = 3.0,
    floor: float = DERISK_FLOOR,
) -> float:
    """Size multiplier for a VWAP *fade* (mean-reversion) entry.

    A fade deliberately enters on the stretched side of VWAP (long below
    it, short above it), so the breakout-style location check -- which
    only measures extension in the trade direction -- can never fire for
    it: a long 5 ATR below VWAP looked "not extended" and traded full
    size into what may be a genuine dislocation / falling knife.

    Here stretch is measured on the fade side. Up to ``soft_stretch_atr``
    (default 3 ATR, the profitable reversion zone) size is untouched;
    beyond that it decays progressively (0.25 per extra ATR: 4 ATR ->
    0.75, 5 ATR -> 0.50) down to ``floor``. It never vetoes: extreme
    fades still participate, just small. Missing/non-finite inputs get
    the floor rather than full size (unverified location != permission
    to size up), matching the fail-closed spirit of
    ``_entry_location_assessment`` without banning the trade.
    """
    floor = max(0.0, min(1.0, float(floor))) if math.isfinite(floor) else DERISK_FLOOR
    if (vwap is None or effective_atr is None
            or not math.isfinite(price) or not math.isfinite(vwap)
            or not math.isfinite(effective_atr) or effective_atr <= 0
            or not math.isfinite(soft_stretch_atr)):
        return floor
    if side == OrderSide.BUY:
        stretch_atr = (vwap - price) / effective_atr   # long fade: below VWAP
    elif side == OrderSide.SELL:
        stretch_atr = (price - vwap) / effective_atr   # short fade: above VWAP
    else:  # pragma: no cover - OrderSide is a closed enum
        return floor
    if stretch_atr <= soft_stretch_atr:
        return 1.0
    return max(floor, 1.0 - 0.25 * (stretch_atr - soft_stretch_atr))


def _entry_location_assessment(
    symbol: str,
    price: float,
    vwap: float | None,
    effective_atr: float | None,
    side: OrderSide,
    max_stretch_atr: float = 3.0,
    fade: bool = False,
) -> tuple[bool, str]:
    """
    Assess whether the proposed entry is structurally sound.
    Blocks entries that are too extended from the VWAP (mathematically exhausted).

    With ``fade=True`` the entry is a mean-reversion fade: extension on
    the fade side is the setup, not exhaustion, so stretch never vetoes
    -- the caller is expected to size via ``_fade_stretch_multiplier``
    (beyond ~3 ATR the multiplier decays toward the 0.30 floor). Only
    missing/non-finite inputs still fail closed.

    Returns (approved, reason).
    """
    # =============================================================================
    # [MODIFIED 2026-10-14]: Fail-Closed on Missing VWAP or ATR (P1-16 / P1-19)
    # ORIGINAL INTENT: Failed open (returned True) when VWAP or ATR was None or <= 0.
    # REASON FOR CHANGE: Enforce P1-16 / P1-19 requirement: fail-closed on uncalculated / missing indicators.
    # SAFE ROLLBACK: Previous return True line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # if vwap is None or effective_atr is None or effective_atr <= 0:
    #     return True, "Missing VWAP or ATR, allowing by default"
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # NaN/inf must fail closed too: NaN comparisons are all False, so a
    # NaN price/vwap/atr would otherwise sail through the stretch check.
    if (vwap is None or effective_atr is None
            or not math.isfinite(price) or not math.isfinite(vwap)
            or not math.isfinite(effective_atr) or effective_atr <= 0
            or not math.isfinite(max_stretch_atr)):
        return False, "Missing/non-finite price, VWAP or ATR: entry location unverified"
    # =============================================================================

    if fade:
        mult = _fade_stretch_multiplier(price, vwap, effective_atr, side)
        stretch_atr = abs(price - vwap) / effective_atr
        return True, (f"Fade location: {stretch_atr:.1f} ATR from VWAP; "
                      f"size multiplier {mult:.2f} (derisk beyond 3 ATR, no veto)")

    distance_to_vwap = price - vwap

    if side == OrderSide.BUY:
        # For a LONG breakout, if price is far ABOVE the VWAP, it's exhausted.
        stretch_atr = distance_to_vwap / effective_atr
        if stretch_atr > max_stretch_atr:
            return False, f"Price is extremely extended from VWAP ({stretch_atr:.1f} ATRs > {max_stretch_atr} limit). Reward:Risk is inverted."
    elif side == OrderSide.SELL:
        # For a SHORT breakout, if price is far BELOW the VWAP, it's exhausted.
        # Note: distance_to_vwap will be negative.
        stretch_atr = -distance_to_vwap / effective_atr
        if stretch_atr > max_stretch_atr:
            return False, f"Price is extremely extended below VWAP ({stretch_atr:.1f} ATRs > {max_stretch_atr} limit). Reward:Risk is inverted."

    return True, "Location structurally sound"
