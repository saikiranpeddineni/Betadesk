import pytest
from app.risk.manager import strict_entry_room, AccountContext
from app.config import RiskConfig
from app.core.domain import OrderSide, OrderType, Position, Order, Signal, SignalAction
from tests.test_sweep_b_execution_safety import make_rm, bars, MID_SESSION

def account(**kw):
    defaults = dict(equity=1000, cash=1000, buying_power=4000, positions=[], day_pnl=0,
                    session_start_equity=1000, peak_equity=1000, day_trades_today=0, is_paper=True)
    return AccountContext(**{**defaults, **kw})

def limits(**kw):
    return dict(strict_account_limits=True, risk_per_trade_pct=.5, max_initial_position_usd=5,
                max_initial_portfolio_usd=30, max_position_pct=20, max_daily_loss_pct=3,
                max_same_direction_heat_pct=2, max_portfolio_heat_pct=3,
                include_stop_costs_in_budget=True, economics_slippage_bps=5,
                economics_commission_per_share=.0035, **kw)

@pytest.mark.parametrize("long", [False,True])
@pytest.mark.parametrize("expensive", [True,False])
def test_floor(long,expensive):
    frame=bars()
    if expensive:
        frame[['open','high','low','close']]*=3
    price=float(frame.close.iloc[-1])
    s=Signal(symbol='MRNA', strategy='orb', confidence=.8, price=price,
             action=SignalAction.ENTER_LONG if long else SignalAction.ENTER_SHORT,
             stop_loss=price-2 if long else price+2)
    rm=make_rm(**limits())
    d=rm.evaluate_entry(s,account(),frame,now=MID_SESSION)
    if expensive:
        assert not d.approved and 'risk cap' in d.reason,d.reason
    else:
        assert d.approved,d.reason
        o=d.order
        assert o.qty*max(price,o.limit_price)<=200
        assert o.qty*(abs(o.limit_price-o.stop_loss)+o.stop_loss*.0005+.007)<=5

def test_daily_remaining():
    cfg=RiskConfig(**limits())
    p=Position(symbol='ABC',qty=2,avg_entry_price=50,market_price=51,initial_risk=1,stop_loss=49)
    order=Order(symbol='XYZ',side=OrderSide.SELL,qty=3,filled_qty=1,order_type=OrderType.LIMIT,
                limit_price=20,stop_loss=21)
    ctx=account(day_pnl=-23,positions=[p],pending_orders=[order],pending_entry_symbols=['XYZ'])
    assert strict_entry_room(ctx,cfg,'MU',OrderSide.BUY)==pytest.approx(7-2*(2+.0245+.007)-2*(1+.0105+.007))
    ctx.day_pnl=-24
    assert strict_entry_room(ctx,cfg,'MU',OrderSide.BUY)==0
    assert strict_entry_room(account(pending_unknown=True),cfg,'MU',OrderSide.BUY)==0

def test_cluster_includes_pending():
    cfg=RiskConfig(**limits(max_correlated_sector_positions=1))
    o=Order(symbol='SOXS',side=OrderSide.BUY,qty=1,order_type=OrderType.LIMIT,limit_price=20,stop_loss=19)
    assert strict_entry_room(account(pending_orders=[o]),cfg,'AMD',OrderSide.SELL)==0
    assert strict_entry_room(account(pending_orders=[o]),cfg,'MRNA',OrderSide.SELL)==5
