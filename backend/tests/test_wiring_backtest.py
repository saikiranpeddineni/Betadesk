"""Wiring-audit regression tests: backtest engine/metrics/analyze script."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from pydantic import ValidationError

from app.backtest.engine import (
    BacktestParams,
    ReplayDataManager,
    _final_flatten,
    _isolated_sec_cache,
    run_backtest,
)
from app.backtest.metrics import compute_metrics, max_drawdown_pct
from app.core.domain import TradeRecord

START = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
END = datetime(2026, 1, 6, 21, 0, tzinfo=UTC)
ET = ZoneInfo("America/New_York")


def _params(**kw) -> BacktestParams:
    return BacktestParams(symbols=["SPY"], start=START, end=END, **kw)


def _frame(n=30, start=START, price=100.0) -> pd.DataFrame:
    idx = pd.date_range(start=start, periods=n, freq="1min", tz="UTC")
    return pd.DataFrame(
        {"open": price, "high": price + 1, "low": price - 1,
         "close": price + 0.5, "volume": 1000.0}, index=idx)


# ---- param validation -------------------------------------------------------

def test_params_normalize_symbols_upper():
    assert _params().symbols == ["SPY"]
    p = BacktestParams(symbols=[" spy ", "nvda"], start=START, end=END,
                       core_watchlist=["aapl", "AAPL", " msft "])
    assert p.symbols == ["SPY", "NVDA"]
    assert p.core_watchlist == ["AAPL", "MSFT"]


@pytest.mark.parametrize("kw", [
    {"symbols": []},
    {"symbols": ["SPY", "spy"]},
    {"symbols": ["  "]},
    {"starting_cash": 0},
    {"starting_cash": -5},
    {"starting_cash": float("inf")},
    {"slippage_bps": 10_000},
    {"commission_per_share": 5.0},
    {"start": datetime(2026, 1, 5, 14, 30)},          # naive
    {"end": datetime(2026, 1, 6, 21, 0)},             # naive
    {"start": END, "end": START},                     # start >= end
    {"start": START, "end": START},
])
def test_params_reject_invalid(kw):
    base = {"symbols": ["SPY"], "start": START, "end": END}
    base.update(kw)
    with pytest.raises(ValidationError):
        BacktestParams(**base)


# ---- ReplayDataManager ------------------------------------------------------

class _FakeRealData:
    def __init__(self):
        self.calls = []

    async def history(self, symbol, timeframe, start, end, prefer_cache=True):
        self.calls.append((symbol, timeframe, start, end))
        if timeframe == "1Day":
            idx = pd.DatetimeIndex(
                [pd.Timestamp("2026-01-02", tz=ET), pd.Timestamp("2026-01-05", tz=ET)])
            return pd.DataFrame(
                {"open": [90.0, 999.0], "high": [95.0, 999.0], "low": [89.0, 999.0],
                 "close": [94.0, 999.0], "volume": [10.0, 999.0]}, index=idx)
        return _frame(10)


def _replay(frames=None, real=None) -> ReplayDataManager:
    return ReplayDataManager(frames or {"SPY": _frame(30)}, real or _FakeRealData())


async def test_poll_case_insensitive_and_last_prices_upper():
    dm = _replay()
    out = await dm.poll(["spy"])
    assert list(out) == ["SPY"]
    assert dm.last_prices(["spy"]) == {"SPY": 100.5}


def test_frame_resamples_and_raises_on_unknown_timeframe():
    dm = _replay()
    dm.current_ts = dm.all_ts[-1]
    five = dm.frame("spy", "5Min")
    assert 0 < len(five) < 30
    assert (five.index[1] - five.index[0]) == pd.Timedelta(minutes=5)
    with pytest.raises(ValueError):
        dm.frame("SPY", "3Min")


async def test_history_before_first_tick_returns_nothing():
    dm = _replay()
    assert dm.current_ts is None
    out = await dm.history("SPY", "1Min", START, END)
    assert out.empty  # no present-day lookahead before replay starts


async def test_history_limit_and_clamp():
    dm = _replay()
    dm.current_ts = dm.all_ts[5]
    out = await dm.history("SPY", "1Min", START, END, limit=3)
    assert len(out) == 3
    assert out.index.max() <= dm.current_ts


async def test_daily_cache_key_includes_range_and_partial_bar_et_index():
    real = _FakeRealData()
    dm = _replay(real=real)
    dm.current_ts = pd.Timestamp("2026-01-05 15:00", tz="UTC")  # 10:00 ET
    start_a = datetime(2025, 12, 1, tzinfo=UTC)
    start_b = datetime(2025, 11, 1, tzinfo=UTC)
    out_a = await dm.history("SPY", "1Day", start_a, END)
    await dm.history("SPY", "1Day", start_a, END)   # cache hit
    await dm.history("SPY", "1Day", start_b, END)   # different range: refetch
    assert len(real.calls) == 2
    # Partial bar for today is indexed at ET midnight, not UTC midnight,
    # and carries replay prices (not the final 999 daily bar).
    today_row = out_a.loc[pd.Timestamp("2026-01-05", tz=ET)]
    assert today_row["close"] == 100.5
    assert 999.0 not in set(out_a["close"])


# ---- final flatten / SEC isolation ------------------------------------------

async def test_final_flatten_drains_fills_instead_of_discarding():
    drained = []

    class Broker:
        _fills = ["fill-1"]

        async def flatten_all(self, reason="flatten"):
            return []

        async def positions(self):
            return []

        def drain_fills(self):  # must NOT be called by _final_flatten
            raise AssertionError("fills discarded via broker.drain_fills()")

    async def _drain(now):
        drained.append(now)
        Broker._fills = []

    engine = SimpleNamespace(broker=Broker(), _drain_fills=_drain)
    warnings: list[str] = []
    await _final_flatten(engine, START, warnings)
    assert drained and warnings == []


async def test_final_flatten_warns_when_still_open():
    class Broker:
        _fills: list = []

        async def flatten_all(self, reason="flatten"):
            return []

        async def positions(self):
            return [SimpleNamespace(symbol="SPY")]

    async def _drain(now):
        return None

    engine = SimpleNamespace(broker=Broker(), _drain_fills=_drain)
    warnings: list[str] = []
    await _final_flatten(engine, START, warnings)
    assert any("left positions open: SPY" in w for w in warnings)


def test_sec_cache_isolated_and_restored():
    from app.data import sec_edgar

    sec_edgar._FILING_CACHE["SPY"] = {"items": ["3.02"]}
    try:
        with _isolated_sec_cache():
            assert sec_edgar._FILING_CACHE == {}
            sec_edgar._FILING_CACHE["NVDA"] = {"items": []}
        assert sec_edgar._FILING_CACHE == {"SPY": {"items": ["3.02"]}}
    finally:
        sec_edgar._FILING_CACHE.clear()


# ---- metrics ----------------------------------------------------------------

def _trade(pnl: float) -> TradeRecord:
    return TradeRecord(symbol="A", side="long", qty=1, entry_price=1,
                       exit_price=1, entry_at=START, exit_at=START, pnl=pnl,
                       pnl_pct=0.0, r_multiple=0.0, strategy="t")


def test_metrics_breakeven_not_a_loss_and_short_span_cagr():
    curve = [(START + timedelta(days=i), eq)
             for i, eq in enumerate([100.0, 110.0, 99.0, 120.0])]
    m = compute_metrics(curve, [_trade(10.0), _trade(0.0), _trade(-5.0)], 100.0)
    assert m["breakeven_trades"] == 1
    assert m["avg_loss"] == -5.0          # breakeven not averaged in
    assert m["cagr_pct"] is None          # 3-day span: no annualization


def test_metrics_sharpe_uses_sample_std():
    # ET-session closes: +10%, -10%, +21.21% style series over 4 sessions.
    curve = [(datetime(2026, 1, 5 + i, 21, 0, tzinfo=UTC), eq)
             for i, eq in enumerate([100.0, 110.0, 99.0, 120.0])]
    m = compute_metrics(curve, [], 100.0)
    rets = pd.Series([0.10, -0.10, 120.0 / 99.0 - 1.0])
    expected = round(rets.mean() / rets.std(ddof=1) * math.sqrt(252), 2)
    assert m["sharpe"] == expected


def test_metrics_et_session_resample_not_utc():
    # Two points in the same ET session but different UTC days
    # (2026-01-05 20:00 ET = 01-06 01:00 UTC) must collapse to one session.
    curve = [
        (datetime(2026, 1, 5, 21, 0, tzinfo=UTC), 100.0),   # 16:00 ET Jan 5
        (datetime(2026, 1, 6, 1, 0, tzinfo=UTC), 50.0),     # 20:00 ET Jan 5
        (datetime(2026, 1, 6, 21, 0, tzinfo=UTC), 110.0),   # 16:00 ET Jan 6
        (datetime(2026, 1, 7, 21, 0, tzinfo=UTC), 121.0),
    ]
    m = compute_metrics(curve, [], 100.0)
    # Daily ET closes 50, 110, 121 -> rets +120%, +10%; UTC resample would
    # give 100, 50, 110, 121 (3 rets) and a different Sharpe.
    rets = pd.Series([1.2, 0.1])
    assert m["sharpe"] == round(rets.mean() / rets.std(ddof=1) * math.sqrt(252), 2)


def test_metrics_equity_nonpositive_guard():
    idx = pd.date_range(START, periods=3, freq="1D", tz="UTC")
    assert max_drawdown_pct(pd.Series([100.0, 50.0, -10.0], index=idx)) == 100.0
    assert max_drawdown_pct(pd.Series([-5.0, -10.0], index=idx[:2])) == 0.0
    curve = [(START + timedelta(days=40 * i), eq)
             for i, eq in enumerate([100.0, -5.0])]
    assert compute_metrics(curve, [], 100.0)["cagr_pct"] is None


# ---- analyze_missed_winners ---------------------------------------------------

def test_analyze_helpers():
    import analyze_missed_winners as amw

    trade = {"symbol": "SPY", "side": "long", "entry_price": 100.0,
             "exit_price": 102.0, "r_multiple": 1.0,
             "initial_risk_per_share": 0.75,
             "exit_at": "2026-01-05T15:00:00+00:00"}
    exit_ts = datetime(2026, 1, 5, 15, 0, tzinfo=UTC).timestamp()
    bars = [{"t": exit_ts - 60, "h": 200.0}, {"t": exit_ts, "h": 190.0},
            {"t": exit_ts + 60, "h": 105.0}]
    assert amw.bars_after_exit(bars, trade) == [bars[2]]  # strictly after
    assert amw.risk_per_share(trade) == 0.75              # stored wins
    del trade["initial_risk_per_share"]
    assert amw.risk_per_share(trade) == 2.0               # derived from R
    args = amw.parse_args(["--date", "2026-01-05", "--port", "9999"])
    assert (args.date, args.port) == ("2026-01-05", 9999)


# ---- end-to-end wiring --------------------------------------------------------

async def test_run_backtest_warnings_and_progress(tmp_path):
    from app.ai.model import SignalModel
    from app.data.manager import DataManager
    from app.data.synthetic import SyntheticProvider

    data = DataManager(SyntheticProvider(), tmp_path / "cache.db")
    model = SignalModel(tmp_path / "models")  # untrained -> heuristic
    progress: list[float] = []
    result = await run_backtest(
        data, model,
        BacktestParams(
            symbols=["SPY"], start=datetime(2026, 1, 5, tzinfo=UTC),
            end=datetime(2026, 1, 5, 23, 59, tzinfo=UTC),
            strategies={"no_such_strategy": {"enabled": True}}),
        on_progress=progress.append)
    joined = "\n".join(result.warnings)
    assert "SEC EDGAR" in joined
    assert "deterministic local council" in joined
    assert "heuristic" in joined
    assert "Unknown strategies ignored: no_such_strategy" in joined
    assert progress and progress[-1] == 1.0
    assert all(0.0 <= p <= 1.0 for p in progress)
    assert progress == sorted(progress)


def test_unpinned_scan_requires_enabled_scanner():
    from app.api.routes import BacktestBody
    body = BacktestBody(symbols=[], disable_scanner=False)
    params = BacktestParams(symbols=body.symbols, disable_scanner=body.disable_scanner,
                            start=START, end=END)
    assert not params.symbols and not params.core_watchlist
    with pytest.raises(ValueError):
        BacktestBody(symbols=[])
    with pytest.raises(ValueError):
        BacktestParams(symbols=[" "], disable_scanner=False, start=START, end=END)


async def test_run_backtest_does_not_cancel_unrelated_tasks(tmp_path):
    """Regression: run_backtest() must not cancel unrelated concurrent tasks
    (e.g. Uvicorn /ws connections) on the shared event loop."""
    import asyncio
    from app.ai.model import SignalModel
    from app.data.manager import DataManager
    from app.data.synthetic import SyntheticProvider

    data = DataManager(SyntheticProvider(), tmp_path / "cache.db")
    model = SignalModel(tmp_path / "models")

    started = asyncio.Event()
    release = asyncio.Event()

    async def _unrelated_ws_like_task() -> str:
        started.set()
        await release.wait()
        return "alive"

    # Simulate a task created *during* the replay by scheduling it on a short
    # callback right after run_backtest enters its loop.
    unrelated: asyncio.Task | None = None

    def _on_progress(_frac: float) -> None:
        nonlocal unrelated
        if unrelated is None:
            unrelated = asyncio.get_running_loop().create_task(_unrelated_ws_like_task())

    result = await run_backtest(
        data, model,
        BacktestParams(
            symbols=["SPY"], start=datetime(2026, 1, 5, tzinfo=UTC),
            end=datetime(2026, 1, 5, 23, 59, tzinfo=UTC)),
        on_progress=_on_progress,
    )
    assert result.bars_processed > 0
    assert unrelated is not None
    assert not unrelated.cancelled(), "run_backtest() cancelled an unrelated task"
    release.set()
    assert await unrelated == "alive"
