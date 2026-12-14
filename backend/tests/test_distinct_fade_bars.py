"""Bar-based VWAP confirmation through the real strategy entry points."""
from datetime import datetime

import pytest

from app.core.domain import Position, SignalAction
from app.strategies.momentum import MomentumCross
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.trend_pullback import TrendPullback
from tests.test_wiring_audit_momentum_bear_trend import ET, ctx, frame, momentum_long_frame
from tests.test_strategy_research_upgrades import _orbgap_orb_short_frame, _orbgap_orb_ctx


@pytest.mark.parametrize("factory,required", [(MomentumCross, 2), (TrendPullback, 3),
                                               (OpeningRangeBreakout, 2)])
@pytest.mark.parametrize("side", [1, -1])
def test_distinct_fade_minutes(factory, required, side):
    strategy = factory()
    price = 100 - side * 2
    pos = Position(symbol="TEST", qty=10 * side, initial_qty=10 * side,
                   avg_entry_price=100, market_price=price, strategy=strategy.name,
                   opened_at=datetime(2026, 1, 6, 10, 0, tzinfo=ET))
    bars = frame(close=[price] * 40, vwap=[100.] * 40, atr14=[1.] * 40)
    def check(minute, vwap=100.):
        data = bars.shift(minute, freq="min").assign(vwap=vwap)
        return strategy.on_bar(ctx(position=pos), "TEST", data)
    for _ in range(4):
        assert check(0) is None
    assert check(0, price) is None
    assert check(1) is None
    assert check(0) is None
    assert check(2, float("nan")) is None
    for i in range(required - 2):
        assert check(3 + i) is None
    sig = check(required + 1)
    assert sig and sig.action == SignalAction.EXIT
    if side < 0:
        assert ">" in sig.reason or "above" in sig.reason
    strategy.reset()
    assert check(required + 2) is None


def test_invalid_vwap_cannot_qualify_momentum_long():
    assert MomentumCross().on_bar(ctx(), "TEST", momentum_long_frame()) is not None
    assert MomentumCross().on_bar(ctx(), "TEST", momentum_long_frame().assign(vwap=0.)) is None


def test_required_orb_short_alignment_needs_vwap():
    data = _orbgap_orb_short_frame()
    context = _orbgap_orb_ctx(dist=-1., vol_z=2.5)
    assert OpeningRangeBreakout().on_bar(context, "TEST", data) is not None
    assert OpeningRangeBreakout().on_bar(context, "TEST", data.assign(vwap=float("nan"))) is None
