from app.core.domain import OrderSide
import logging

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
    if vwap is None or effective_atr is None or effective_atr <= 0:
        return True, "Missing VWAP or ATR, allowing by default"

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
