import logging
import math

from app.core.domain import OrderSide

log = logging.getLogger(__name__)

def _entry_location_assessment(
    symbol: str,
    price: float,
    vwap: float | None,
    effective_atr: float | None,
    side: OrderSide,
    max_stretch_atr: float = 3.0
) -> tuple[bool, str]:
    """
    Assess whether the proposed entry is structurally sound.
    Blocks entries that are too extended from the VWAP (mathematically exhausted).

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
