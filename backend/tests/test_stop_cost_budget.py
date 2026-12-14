from app.config import RiskConfig
from app.core.domain import Order, OrderSide, OrderType, Position, Signal, SignalAction
from app.risk.manager import initial_risk_room
from tests.test_sweep_b_execution_safety import MID_SESSION, bars, ctx, make_rm
import pytest


def test_commissions_and_stop_slippage_reserved_for_open_and_pending_shares():
    cfg = RiskConfig(max_initial_portfolio_usd=1800, include_stop_costs_in_budget=True,
                     economics_slippage_bps=5, economics_commission_per_share=.0035)
    pos = Position(symbol="XYZ", qty=-800, avg_entry_price=100, stop_loss=97,
                   initial_risk=2, market_price=95)
    order = Order(symbol="ABC", side=OrderSide.BUY, qty=100, filled_qty=30,
                  order_type=OrderType.LIMIT, limit_price=99, stop_loss=97)
    account = ctx(positions=[pos], pending_orders=[order], pending_entry_symbols=["ABC"])
    expected = 1800 - 800 * (2 + 102 * .0005 + .007) - 70 * (2 + 97 * .0005 + .007)
    assert initial_risk_room(account, cfg) == pytest.approx(expected)


@pytest.mark.parametrize("long", [False, True])
def test_budget_includes_friction_at_worst_permitted_fill(long):
    frame = bars()
    price = float(frame.close.iloc[-1])
    signal = Signal(symbol="AAPL", strategy="orb", confidence=.8, price=price,
                    action=SignalAction.ENTER_LONG if long else SignalAction.ENTER_SHORT,
                    stop_loss=price + (-2 if long else 2))
    rm = make_rm(max_initial_position_usd=50, include_stop_costs_in_budget=True,
                 economics_slippage_bps=10, economics_commission_per_share=.01)
    decision = rm.evaluate_entry(signal, ctx(), frame, now=MID_SESSION)
    assert decision.approved, decision.reason
    o = decision.order
    assert o.qty * (abs(o.limit_price-o.stop_loss) + o.stop_loss*.001 + .02) <= 50
