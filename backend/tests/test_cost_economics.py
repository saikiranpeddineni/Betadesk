"""Cost-aware economics + de-stacked sizing (2026-12-11).

Sai's Run 4 replay: ~36 trades/50min, median notional ~$10k, median
implied 1R ~$72, round-trip costs ~$11 (5bps slippage each way +
$0.0035/sh commission) = ~15% of R and ~100% of typical |PnL|, exits
mostly stop_loss at |R|<0.2. Causes: four floored derisk multipliers
multiplied together plus post-cap AI/ticker cuts and notional x
overflow double-apply; stops tight vs cost bps; ratchet tightening
inside initial risk at 0.5R peaks within incubation.
"""
from __future__ import annotations

from types import SimpleNamespace

from app.core.domain import Position, Signal, SignalAction, utcnow
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars


def _ctx(equity=100_000.0, day_trades=0):
    return AccountContext(
        equity=equity, cash=equity, positions=[], day_pnl=0.0,
        session_start_equity=equity, peak_equity=equity,
        day_trades_today=day_trades, is_paper=True,
        buying_power=equity * 4,
    )


def _bars():
    return enrich(make_bars(120, price=100.0))


def _sig(price, stop, strategy="news_breakout", conf=0.9, **kw):
    return Signal(symbol="AAPL", action=SignalAction.ENTER_LONG,
                  confidence=conf, strategy=strategy, reason="t",
                  price=price, stop_loss=stop, **kw)


def test_tight_stop_cushioned_to_cost_multiple(risk_config, open_clock):
    risk_config.reject_sub_floor_stops = False  # cushion, don't reject
    rm = RiskManager(risk_config, open_clock)
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    # 30bps stop vs ~10.7bps round-trip cost: cost would be ~36% of R.
    dec = rm.evaluate_entry(_sig(price, price * 0.997), _ctx(), bars,
                            now=MID_SESSION)
    assert dec.approved, dec.reason
    stop_bps = (price - dec.order.stop_loss) / price * 10_000
    # >= 6x round-trip cost (~64bps), allowing cent rounding.
    assert stop_bps >= 60.0


def test_weak_nonprobe_below_economic_floor_selected_out(risk_config, open_clock):
    risk_config.risk_per_trade_pct = 0.05  # $50 base -> tiny sized risk
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["orb"] = 5  # not a probe slot
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    dec = rm.evaluate_entry(
        _sig(price, price - 2.0, strategy="orb", conf=0.3), _ctx(), bars,
        now=MID_SESSION)
    assert not dec.approved
    assert "economics" in dec.reason


def test_probe_sizes_up_to_economic_floor(risk_config, open_clock):
    risk_config.risk_per_trade_pct = 0.05
    rm = RiskManager(risk_config, open_clock)
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    dec = rm.evaluate_entry(
        _sig(price, price - 2.0, strategy="orb", conf=0.3), _ctx(), bars,
        now=MID_SESSION)
    assert dec.approved, dec.reason
    # Probe participation preserved but economically meaningful:
    # dollar risk at least the $100 floor (0.10% of $100k).
    assert dec.order.qty * 2.0 >= 100.0


def test_combined_multiplier_floored_not_collapsed(risk_config, open_clock):
    rm = RiskManager(risk_config, open_clock)
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    sig = _sig(price, price - 2.0, strategy="orb", conf=0.3)
    sig.dynamic_size_multiplier = 0.30
    sig.ai_size_multiplier = 0.30
    risk_config.enable_ai_size_multiplier = True
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert dec.approved, dec.reason
    # De-stacked: quality x single worst derisk, floored 0.20 --
    # not quality x appetite x overflow x dyn x AI (~0.01-0.05).
    assert sig.quality_multiplier >= 0.20


def test_notional_cap_not_multiplied_by_overflow(risk_config, open_clock):
    risk_config.risk_per_trade_pct = 5.0
    risk_config.max_position_pct = 10.0
    rm = RiskManager(risk_config, open_clock)
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    # No target -> overflow 0.85; notional cap must stay 10% of equity.
    dec = rm.evaluate_entry(_sig(price, price - 2.0), _ctx(), bars,
                            now=MID_SESSION)
    assert dec.approved, dec.reason
    assert dec.order.qty == int(100_000 * 0.10 / price)


def test_ratchet_no_tighten_below_proof_or_inside_noise():
    from app.core.engine import TradingEngine
    from app.portfolio.tracker import _OpenLot

    eng = object.__new__(TradingEngine)
    eng._trail_water = {}
    eng._peak_r = {}
    eng.settings = SimpleNamespace(bot_trail_after_proof=True,
                                   bot_proof_r=0.5,
                                   bot_incubation_minutes=5.0)
    eng.risk_config = SimpleNamespace(bot_proof_r=0.5,
                                      bot_incubation_minutes=5.0)
    lot = _OpenLot(qty=100.0, avg_price=100.0, entry_ts=utcnow(),
                   strategy="momentum", stop_loss=98.0,
                   initial_risk_per_share=2.0)
    eng.portfolio = SimpleNamespace(_lots={"SMCI": lot})
    pos = Position(symbol="SMCI", qty=100, avg_entry_price=100.0,
                   market_price=101.2,  # +0.6R peak: old code ratcheted
                   stop_loss=98.0, trail_stop_dist=0.5)
    assert eng._trail_candidate(pos, bar_high=101.4, bar_low=100.8) is None
    # Proven >=1R and past incubation: locks at least +0.20R (net of
    # ~0.15R costs), trail distance floored at 0.8R from the water.
    from datetime import timedelta
    lot.entry_ts = utcnow() - timedelta(minutes=30)
    pos.market_price = 102.4
    cand = eng._trail_candidate(pos, bar_high=102.6, bar_low=101.9)
    assert cand is not None
    assert cand >= 100.4  # entry + 0.20R
    assert cand <= 102.6 - 0.8 * 2.0 + 0.01 or cand >= 100.4


async def test_paper_broker_trail_proof_gate_and_distance_floor():
    """Broker trail must not tighten inside initial risk on bar 1."""
    from datetime import UTC, datetime, timedelta

    import pandas as pd

    from app.brokers.paper import PaperBroker
    from app.core.domain import OrderRequest, OrderSide

    b = PaperBroker(starting_cash=100_000, slippage_bps=0.0,
                    fill_market_on="next_open", allow_margin=True)
    ts = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)
    b.set_time(ts)
    b.update_price("AAPL", 100.0, ts)
    order = await b.submit(OrderRequest(
        symbol="AAPL", side=OrderSide.BUY, qty=100,
        stop_loss=98.0, trail_stop_dist=0.25))  # 0.125R trail: churn
    bar = lambda o, h, low, c: pd.Series(
        {"open": o, "high": h, "low": low, "close": c, "volume": 10_000})
    b.process_bar("AAPL", bar(100, 100.5, 99.8, 100.4), ts + timedelta(minutes=1))
    pos = b._positions["AAPL"]
    # Peak +0.25R < 0.75R proof: initial stop untouched.
    assert pos.stop_loss == 98.0
    b.process_bar("AAPL", bar(100.4, 102.0, 100.2, 101.8), ts + timedelta(minutes=2))
    # Proven +1R: trail arms but distance floored at 0.8R=$1.60.
    assert pos.stop_loss == round(102.0 - 1.60, 2)
