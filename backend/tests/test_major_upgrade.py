"""Major mechanism upgrade (2026-12-11): share-of-actual selection,
expectancy reweighting, trend swing geometry, VWAP widened-stop
recheck, economics expectancy gate, per-strategy telemetry.

No halts/bans: selection is shadow-scored, probes exempt, floors keep
every strategy participating. Only-profits is not a property any code
can guarantee; these fix measured loss mechanisms.
"""
from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core.domain import Signal, SignalAction, TradeRecord
from app.core.expectancy import ExpectancyTracker
from app.core.peak import harvest_action
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars

ET = ZoneInfo("America/New_York")


def _ctx(day_trades=0):
    return AccountContext(
        equity=100_000.0, cash=100_000.0, positions=[], day_pnl=0.0,
        session_start_equity=100_000.0, peak_equity=100_000.0,
        day_trades_today=day_trades, is_paper=True,
        buying_power=400_000.0)


def _bars():
    return enrich(make_bars(120, price=100.0))


def _sig(price, strategy="trend_pullback", **kw):
    return Signal(symbol="AAPL", action=SignalAction.ENTER_LONG,
                  confidence=0.7, strategy=strategy, reason="t",
                  price=price, stop_loss=price - 2.0,
                  take_profit=price + 3.0, **kw)


def test_share_of_actual_entries_fires_at_real_pace(risk_config, open_clock):
    # Run 4 pace: 63 entries/day, trend 19/day = 30% (under bar);
    # a burst to 40% share must select marginal setups out even
    # though nominal-capacity cap (35 of 100) was never reached.
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today.update(
        {"trend_pullback": 12, "orb": 10, "bb_squeeze": 8})  # 40% share
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    dec = rm.evaluate_entry(
        _sig(price, dynamic_size_multiplier=0.30), _ctx(), bars,
        now=MID_SESSION)
    assert not dec.approved and "share" in dec.reason
    # Below 15 total entries the share is unstable: no share selection.
    rm2 = RiskManager(risk_config, open_clock)
    rm2.participation.submitted_today.update({"trend_pullback": 6, "orb": 4})
    dec2 = rm2.evaluate_entry(
        _sig(price, dynamic_size_multiplier=0.30), _ctx(), bars,
        now=MID_SESSION)
    assert "share bar" not in dec2.reason
    # Probe exempt even at dominant share of others.
    rm3 = RiskManager(risk_config, open_clock)
    rm3.participation.submitted_today.update(
        {"trend_pullback": 30, "orb": 10})
    dec3 = rm3.evaluate_entry(
        _sig(price, strategy="rsi2_reversion",
             dynamic_size_multiplier=0.30), _ctx(), bars, now=MID_SESSION)
    assert "share bar" not in dec3.reason


def test_expectancy_50_losing_episodes_shrink_no_weekday_masking():
    base = datetime(2026, 12, 7, 11, 0, tzinfo=ET)  # Monday
    for wd in (3, 4):  # Thu/Fri priors used to mask the record
        t = ExpectancyTracker()
        day = base + timedelta(days=wd)
        start = t.multiplier("trend_pullback", True, time(11, 0),
                             weekday=wd, now=day)
        for i in range(50):
            dte = day + timedelta(days=7 * (i // 10))
            t.record("trend_pullback", True, -0.35,
                     entry_at=dte, now=dte, recorded_at=dte)
        after = t.multiplier("trend_pullback", True, time(11, 0),
                             weekday=wd, now=day + timedelta(days=28))
        assert after < start - 0.15, (wd, start, after)
        assert after <= 0.45, (wd, after)  # no Thu/Fri rise
        assert after >= 0.35               # floor: never banned
        for i in range(60):
            dte = day + timedelta(days=35 + 7 * (i // 10))
            t.record("trend_pullback", True, 0.5,
                     entry_at=dte, now=dte, recorded_at=dte)
        rec = t.multiplier("trend_pullback", True, time(11, 0),
                           weekday=wd, now=day + timedelta(days=70))
        assert rec > after + 0.5  # recovery preserved


def test_trend_geometry_defaults_and_clamps():
    from app.strategies.trend_pullback import TrendPullback
    tr = TrendPullback({"reward_risk": 3.0, "max_stop_atr": 3.0,
                        "stop_atr_buffer": 0.75})
    assert tr.params["reward_risk"] == 1.6
    assert tr.params["max_stop_atr"] == 1.25
    assert tr.params["stop_atr_buffer"] == 0.5
    assert TrendPullback().params["reward_risk"] == 1.2


def test_trend_decay_harvest_peak_floor():
    # Sub-0.75R peak: no decay banking (tiny-win manufacture).
    assert harvest_action(0.4, 0.5, 0.9, 30,
                          min_harvest_peak_r=0.75) is None
    # Proven peak still banks; thesis break unchanged.
    assert harvest_action(0.4, 0.8, 0.9, 30,
                          min_harvest_peak_r=0.75) == "harvest_tranche"
    assert harvest_action(-0.4, 0.1, 0.9, 30,
                          min_harvest_peak_r=0.75) == "exit"


def test_vwap_inverted_geometry_probe_size_no_econ_sizeup(
        risk_config, open_clock):
    risk_config.risk_per_trade_pct = 0.5
    risk_config.max_dollar_risk = 400.0
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["vwap_reversion"] = 5
    rm.participation.submitted_today["orb"] = 20  # not probe
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    # Target 0.5 away, raw stop 0.4: widening (0.45% / 0.6 ATR /
    # cost cushion) pushes stop well past target/1.2.
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG,
                 confidence=0.8, strategy="vwap_reversion", reason="t",
                 price=price, stop_loss=price - 0.5,
                 take_profit=price + 0.55)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    if dec.approved:
        # Probe-sized: dollar risk far below the $400 cap x 0.5.
        risk = dec.order.qty * abs(price - dec.order.stop_loss)
        assert risk <= 0.5 * risk_config.max_dollar_risk
    else:
        assert "economics" in dec.reason or "selection" in dec.reason


def test_economics_sizeup_requires_expectancy(risk_config, open_clock):
    # Negative-expectancy non-probe below floor: selected out, not
    # sized up. Probe with same expectancy still trades.
    risk_config.risk_per_trade_pct = 0.5
    risk_config.max_dollar_risk = 90.0  # cap binds qty below econ floor
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["trend_pullback"] = 5
    rm.participation.submitted_today["orb"] = 20
    rm.learned_quality_multiplier = lambda *a, **k: 0.9
    rm._last_expectancy_mult = 0.4
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    # Wide stop -> small qty -> dollar risk below $100 floor after
    # derisks; eff quality high but expectancy < 0.7.
    sig = _sig(price, dynamic_size_multiplier=0.30)
    sig.stop_loss = price - 20.0
    sig.take_profit = price + 30.0
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert not dec.approved and "economics" in dec.reason


def test_per_strategy_telemetry_metrics():
    from app.backtest.metrics import compute_metrics
    t0 = datetime(2026, 10, 12, 15, 0, tzinfo=UTC)
    trades = [
        TradeRecord(symbol="AAA", side="long", qty=10, entry_price=100.0,
                    exit_price=102.0, entry_at=t0, exit_at=t0, pnl=20.0,
                    pnl_pct=2.0, r_multiple=1.2, strategy="trend_pullback",
                    exit_reason="scale_out", eff_quality=0.9),
        TradeRecord(symbol="AAA", side="long", qty=20, entry_price=100.0,
                    exit_price=101.0, entry_at=t0, exit_at=t0, pnl=20.0,
                    pnl_pct=1.0, r_multiple=0.6, strategy="trend_pullback",
                    exit_reason="stop_loss", eff_quality=0.9),
        TradeRecord(symbol="BBB", side="long", qty=10, entry_price=50.0,
                    exit_price=49.0, entry_at=t0, exit_at=t0, pnl=-10.0,
                    pnl_pct=-2.0, r_multiple=-1.0, strategy="vwap_reversion",
                    exit_reason="stop_loss", eff_quality=0.4),
    ]
    m = compute_metrics([(t0, 100_000.0)], trades, 100_000.0)
    tele = m["per_strategy_telemetry"]
    assert tele["trend_pullback"]["scale_out_reach_rate"] == 1.0
    assert tele["trend_pullback"]["exit_reasons"]["scale_out"]["avg_r"] == 1.2
    assert tele["trend_pullback"]["eff_quality_buckets"]["0.8-1.1"]["pnl"] == 40.0
    assert tele["vwap_reversion"]["scale_out_reach_rate"] == 0.0
    assert tele["vwap_reversion"]["eff_quality_buckets"]["<0.5"]["avg_r"] == -1.0
