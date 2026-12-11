"""Share-based selection + effective quality (2026-12-11 Run 4 follow-up).

Run 4 on bd44eac: trend_pullback 280/469 legs (59.7%, PF 0.98) while
rsi2/relative_strength took zero trades. Mechanisms: the 35% soft cap
only shrank size and switched off once peers filled probe slots;
selection beyond nominal capacity counted completed episodes (lagging
legs) so it never fired; learned quality ignored the setup's own
dynamic derisk, so weak-identity setups passed as high quality.
Fixes are selection (shadow-scored), never halts/bans; probe slots
exempt; justified by DB history (trend_pullback -$889; 3rd+ same-
symbol entries -$3,922), not by 5 in-sample days.
"""
from __future__ import annotations

from app.core.domain import Signal, SignalAction
from app.core.participation import ShadowBook
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from tests.conftest import MID_SESSION, make_bars


def _ctx(day_trades=0):
    return AccountContext(
        equity=100_000.0, cash=100_000.0, positions=[], day_pnl=0.0,
        session_start_equity=100_000.0, peak_equity=100_000.0,
        day_trades_today=day_trades, is_paper=True,
        buying_power=400_000.0)


def _bars():
    return enrich(make_bars(120, price=100.0))


def _sig(price, strategy="trend_pullback", conf=0.7, **kw):
    return Signal(symbol="AAPL", action=SignalAction.ENTER_LONG,
                  confidence=conf, strategy=strategy, reason="t",
                  price=price, stop_loss=price - 2.0,
                  take_profit=price + 3.0, **kw)


def test_dominant_strategy_marginal_setup_selected_out(risk_config, open_clock):
    risk_config.max_daily_trades = 100  # soft cap = 35
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["trend_pullback"] = 56  # Run 4 pace
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    # Strategy grades its own setup weak (dyn 0.30): effective quality
    # must not pass the share bar (~0.90 at 56 vs cap 35).
    sig = _sig(price, dynamic_size_multiplier=0.30)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert not dec.approved
    assert "selection:" in dec.reason and "share" in dec.reason


def test_dominant_strategy_exceptional_setup_still_trades(risk_config, open_clock):
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["trend_pullback"] = 36  # just past cap
    # Exceptional learned quality (flat synthetic bars grade ~0.47;
    # aligned Run 4 setups graded ~0.85-1.1 before crowding trim).
    rm.learned_quality_multiplier = lambda *a, **k: 1.2
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    sig = _sig(price, conf=0.95)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    # Either approved outright or rejected for a non-share reason;
    # the share bar at 36/35 is ~0.76 and a clean setup clears it if
    # learned quality is sane. Assert specifically not share-selected.
    assert "share" not in dec.reason or dec.approved


def test_probe_strategy_exempt_from_share_and_reentry(risk_config, open_clock):
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.entries_today_by_symbol["AAPL"] = 5  # symbol heavily traded
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    # rsi2 first probe of the day: re-entry ramp must not block it.
    sig = _sig(price, strategy="rsi2_reversion", conf=0.7,
               dynamic_size_multiplier=0.30)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert "re-entry" not in dec.reason and "share bar" not in dec.reason


def test_same_symbol_third_entry_needs_quality(risk_config, open_clock):
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["trend_pullback"] = 5  # not probe
    rm.entries_today_by_symbol["AAPL"] = 2  # this would be entry #3
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    sig = _sig(price, dynamic_size_multiplier=0.30)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert not dec.approved
    assert "re-entry" in dec.reason


def test_selection_denominator_counts_submissions(risk_config, open_clock):
    # Completed episodes lag legs/open positions: 0 closed today but
    # 100 entries already submitted must trigger overflow selection.
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["orb"] = 60
    rm.participation.submitted_today["bb_squeeze"] = 35
    rm.participation.submitted_today["momentum"] = 5  # not a probe
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    rm.learned_quality_multiplier = lambda *a, **k: 0.4  # weak learned quality
    sig = _sig(price, strategy="momentum", dynamic_size_multiplier=0.30)
    dec = rm.evaluate_entry(sig, _ctx(day_trades=0), bars, now=MID_SESSION)
    assert not dec.approved
    assert "selection:" in dec.reason


def test_shadow_book_dedupes_repeated_signal():
    book = ShadowBook()
    sig = _sig(100.0)
    book.record(sig, "selection", "selection: share bar")
    book.record(sig, "selection", "selection: share bar")
    book.record(sig, "selection", "selection: share bar")
    assert len(book.open) == 1
    assert len(book.suppressed_log) == 1


def test_pipeline_probe_fairness_vs_dominant_incumbent():
    from app.ai.model import SignalModel
    from app.core.domain import Regime
    from app.core.participation import ParticipationTracker
    from app.strategies.pipeline import SignalPipeline

    tracker = ParticipationTracker()
    tracker.submitted_today["trend_pullback"] = 40
    tracker.submitted_today["rsi2_reversion"] = 0
    pipe = SignalPipeline(SignalModel.__new__(SignalModel),
                          ml_threshold=0.0, participation=tracker)
    # Avoid ML model internals: score_action stubbed via monkeypatch-free
    # subclass-free approach -- replace bound method on instance.
    pipe.model.score_action = lambda features, action: 0.6  # type: ignore
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    dominant = _sig(price, strategy="trend_pullback", conf=0.9)
    probe = _sig(price, strategy="rsi2_reversion", conf=0.85)  # >=0.75 score ratio
    accepted, rejected = pipe.process(
        "AAPL", bars, [dominant, probe], Regime.TREND_UP)
    assert accepted and accepted[0].strategy == "rsi2_reversion"
    assert rejected and rejected[0][0].strategy == "trend_pullback"


def test_probe_exempt_from_nominal_capacity_selection(risk_config, open_clock):
    # Day already beyond nominal trades: a peer's first probe still
    # trades (bounded <=2/strategy/day), a non-probe marginal setup
    # is selected out.
    risk_config.max_daily_trades = 60
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["trend_pullback"] = 70
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    probe = _sig(price, strategy="rsi2_reversion",
                 dynamic_size_multiplier=0.30)
    dec = rm.evaluate_entry(probe, _ctx(day_trades=70), bars, now=MID_SESSION)
    assert "selection:" not in dec.reason
    nonprobe = Signal(symbol="MSFT", action=SignalAction.ENTER_LONG,
                             confidence=0.7, strategy="trend_pullback",
                             reason="t", price=price, stop_loss=price - 2.0,
                             take_profit=price + 3.0,
                             dynamic_size_multiplier=0.30)
    dec2 = rm.evaluate_entry(nonprobe, _ctx(day_trades=70), bars,
                             now=MID_SESSION)
    assert not dec2.approved and "selection:" in dec2.reason


def test_replay_mover_meta_rs_percentile_no_lookahead():
    import pandas as pd
    from types import SimpleNamespace

    from app.backtest.engine import _replay_mover_meta

    idx = pd.date_range("2026-10-12 14:30", periods=3, freq="1min", tz="UTC")
    idx2 = pd.date_range("2026-10-13 14:30", periods=3, freq="1min", tz="UTC")
    def frame(prev_close, today_close):
        return pd.DataFrame(
            {"open": [prev_close] * 3 + [today_close] * 3,
             "high": [prev_close] * 3 + [today_close] * 3,
             "low": [prev_close] * 3 + [today_close] * 3,
             "close": [prev_close] * 3 + [today_close] * 3,
             "volume": [1000] * 6},
            index=idx.append(idx2))
    data = SimpleNamespace(frames={
        "AAA": frame(100.0, 110.0),   # +10% strongest
        "BBB": frame(100.0, 100.0),   # flat
        "CCC": frame(100.0, 90.0),    # -10% weakest
    })
    meta = _replay_mover_meta(data, ["AAA", "BBB", "CCC"], idx2[1])
    assert meta["AAA"]["rs_score"] == 1.0
    assert meta["BBB"]["rs_score"] == 0.5
    assert meta["CCC"]["rs_score"] == 0.0


def test_episode_metrics_aggregate_legs():
    from datetime import UTC, datetime, timedelta

    from app.backtest.metrics import compute_metrics
    from app.core.domain import TradeRecord

    t0 = datetime(2026, 10, 12, 15, 0, tzinfo=UTC)
    def leg(pnl, qty, exit_min, entry=t0):
        return TradeRecord(symbol="AAPL", side="long", qty=qty,
                           entry_price=100.0, exit_price=101.0,
                           entry_at=entry,
                           exit_at=entry + timedelta(minutes=exit_min),
                           pnl=pnl, pnl_pct=1.0, strategy="orb")
    trades = [leg(60.0, 50, 30), leg(12.0, 50, 60),          # one episode +72
              leg(-98.0, 100, 20, entry=t0 + timedelta(days=1))]
    m = compute_metrics([(t0, 100_000.0)], trades, 100_000.0)
    assert m["total_trades"] == 3
    assert m["episodes"] == 2
    assert m["episode_win_rate"] == 50.0
    assert m["episode_avg_win"] == 72.0
    assert m["episode_avg_loss"] == -98.0


# ---- 2026-12-11 regression: eff-quality bars were calibrated to the
# old quality scale (share ramp to 1.00 unreachable at low dyn),
# heat halving fired trivially with 1-2 positions, and shadow
# re-arming let fictional outcomes dominate expectancy. ----

def test_share_bar_reachable_for_typical_setup(risk_config, open_clock):
    # Typical aligned setup: quality ~0.95, dyn 0.55 -> eff ~0.70.
    # Just past 35% share of actual entries it must trade (bar ~0.61),
    # not be banned.
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today.update(
        {"trend_pullback": 13, "orb": 12, "bb_squeeze": 11})
    rm.learned_quality_multiplier = lambda *a, **k: 0.95
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    sig = _sig(price, dynamic_size_multiplier=0.55)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert "share bar" not in dec.reason


def test_single_position_heat_does_not_halve_quality(risk_config, open_clock):
    # One open orb position = 100% of heat trivially; next orb entry
    # must not be quality-halved (old rule penalized whoever traded
    # first and triple-counted into selection/economics).
    from app.core.domain import Position
    risk_config.max_daily_trades = 100
    rm = RiskManager(risk_config, open_clock)
    rm.participation.submitted_today["orb"] = 5
    bars = _bars()
    price = float(bars["close"].iloc[-1])
    ctx = _ctx()
    ctx.positions = [Position(symbol="MSFT", qty=100, avg_entry_price=100.0,
                              market_price=100.0, stop_loss=98.0,
                              strategy="orb")]
    sig = _sig(price, strategy="orb", dynamic_size_multiplier=0.55)
    dec = rm.evaluate_entry(sig, ctx, bars, now=MID_SESSION)
    assert "selection:" not in dec.reason and "economics:" not in dec.reason


def test_shadow_book_one_per_setup_per_session():
    book = ShadowBook()
    sig = _sig(100.0)
    book.record(sig, "selection", "selection: share bar")
    book.update("AAPL", 97.0)  # resolves at stop
    book.record(sig, "selection", "selection: share bar")  # same session
    assert len(book.open) == 0  # no serial re-count of one setup
    book.expire_eod()
    book.record(sig, "selection", "selection: share bar")  # next session
    assert len(book.open) == 1
