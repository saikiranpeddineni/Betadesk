"""Regression tests for sweep C: backtest/strategies/settings/expectancy.

Each test pins a bug found in the 2026-12-11 exhaustive sweep (see commit
message). No profitability claim -- these are correctness contracts.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from pydantic import ValidationError

from app.backtest.engine import ReplayDataManager
from app.config import RiskConfig
from app.core.domain import Position, Regime, Signal, SignalAction, TradeRecord
from app.core.engine import TradingEngine
from app.core.expectancy import ExpectancyTracker
from app.core.settings_sync import (
    export_active_preset,
    import_active_preset,
    preset_hash,
    seed_or_sync_settings,
    validate_preset,
)
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager
from app.strategies import create_strategies
from app.strategies.base import StrategyContext
from app.strategies.events import EventType, MarketFacts, detect_event_and_facts
from app.strategies.news_breakout import NewsBreakout
from app.strategies.reversal import VwapReversion
from tests.conftest import MID_SESSION, make_bars


def _ctx():
    return AccountContext(equity=100_000.0, cash=100_000.0, positions=[],
                          day_pnl=0.0, session_start_equity=100_000.0,
                          peak_equity=100_000.0, day_trades_today=0, is_paper=True)


def _trade(qty, r, pnl, entry=None):
    entry = entry or datetime(2026, 1, 6, 15, 30, tzinfo=UTC)
    return TradeRecord(symbol="AAPL", side="long", qty=qty, entry_price=100.0,
                       exit_price=100.0 + r, entry_at=entry,
                       exit_at=datetime(2026, 1, 6, 16, 0, tzinfo=UTC),
                       pnl=pnl, pnl_pct=pnl / 100.0, r_multiple=r,
                       strategy="orb", exit_reason="test")


# --- estimate_peak shadowing / min R:R -------------------------------------

def test_evaluate_entry_without_scale_target_no_unbound_local(open_clock):
    """Signal with scale_out_target set skipped the local import and then
    crashed at predicted_peak (backtest endpoint 500)."""
    rm = RiskManager(RiskConfig(risk_per_trade_pct=1.0), open_clock)
    bars = enrich(make_bars(120, price=100.0))
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8,
                 strategy="orb", price=100.0, stop_loss=98.0,
                 scale_out_target=105.0)
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert dec.approved, dec.reason
    assert dec.order.predicted_peak is not None


def test_min_reward_risk_derisks_low_rr(open_clock):
    rm = RiskManager(RiskConfig(risk_per_trade_pct=1.0, min_reward_risk=1.0),
                     open_clock)
    bars = enrich(make_bars(120, price=100.0))
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8,
                 strategy="vwap_reversion", price=100.0, stop_loss=98.0,
                 take_profit=100.5)  # 0.25R target vs 2.0 stop distance
    dec = rm.evaluate_entry(sig, _ctx(), bars, now=MID_SESSION)
    assert dec.approved and dec.order.qty >= 1  # low R:R derisks to floor


def test_entry_block_windows_validated():
    with pytest.raises(ValidationError):
        RiskConfig(entry_block_windows="09:45-09:30")
    with pytest.raises(ValidationError):
        RiskConfig(entry_block_windows="banana")


# --- episode-level expectancy ----------------------------------------------

def test_expectancy_learns_once_per_episode(open_clock):
    rm = RiskManager(RiskConfig(), open_clock)
    # Scale-out partial: +2R on half, then final leg -1R on half.
    rm.on_trade_closed(_trade(50, 2.0, 100.0), now=MID_SESSION,
                       episode_complete=False)
    assert rm.expectancy.buckets == {}  # nothing learned from a partial
    rm.on_trade_closed(_trade(50, -1.0, -50.0), now=MID_SESSION,
                       episode_complete=True)
    bucket = rm.expectancy.buckets["orb|L"]
    assert bucket.n == pytest.approx(1.0)          # one episode, not two
    assert bucket.sum_r == pytest.approx(0.5)      # qty-weighted R


def test_expectancy_record_uses_replay_clock_for_decay():
    tracker = ExpectancyTracker()
    entry = datetime(2026, 1, 6, 15, 30, tzinfo=UTC)
    tracker.record("orb", True, 1.0, entry_at=entry, symbol="AAPL", now=entry)
    assert tracker.buckets["orb|L"].last_ts == pytest.approx(entry.timestamp())


def test_expectancy_load_state_clamps_corrupt():
    tracker = ExpectancyTracker()
    tracker.load_state({"orb|L": [10_000.0, 1e9, 0.0], "bad": ["x", 1, 2]})
    b = tracker.buckets["orb|L"]
    assert b.n <= 500.0 and b.sum_r <= 5.0 * b.n
    assert "bad" not in tracker.buckets


# --- hard entry windows / param clamping ------------------------------------

def test_preset_params_cannot_widen_hard_window_or_invert_rr():
    strats = {s.name: s for s in create_strategies({
        "news_breakout": {"enabled": True, "params": {
            "start_time": "09:30", "entry_cutoff_time": "15:58",
            "reward_risk": 0.5}},
        "orb": {"enabled": True, "params": {"entry_cutoff_time": "15:58"}},
    })}
    news = strats["news_breakout"]
    # No-halt windows span regular hours; ORB definition window stays.
    assert news.params["start_time"] == "09:30"
    assert news.params["entry_cutoff_time"] == "15:55"
    assert news.params["reward_risk"] >= 1.2
    assert strats["orb"].params["entry_cutoff_time"] == "13:30"
    assert strats["news_breakout"].entry_window_ok(time(15, 45))
    assert strats["news_breakout"].entry_window_ok(time(9, 32))
    assert not strats["orb"].entry_window_ok(time(15, 45))


# --- news catalyst gate ------------------------------------------------------

def _news_ctx(gap_pct, vol_z):
    facts = MarketFacts(distance_from_vwap_pct=1.0, distance_from_open_pct=0.5,
                        distance_from_orb_pct=None, volume_z=vol_z,
                        gap_pct=gap_pct, is_extended=False, is_rejected=False,
                        is_accepted=True)
    return StrategyContext(position=None, equity=100_000.0, regime=Regime.VOLATILE,
                           now=datetime(2026, 1, 6, 15, 30, tzinfo=UTC),
                           event_type=EventType.SHOCK, facts=facts)


def _news_df():
    idx = pd.date_range("2026-01-06 14:30", periods=40, freq="1min", tz="UTC")
    closes = [100.0 + i * 0.1 for i in range(40)]
    return pd.DataFrame({
        "open": [c - 0.05 for c in closes], "high": [c + 0.1 for c in closes],
        "low": [c - 0.1 for c in closes], "close": closes,
        "volume": [100_000.0] * 40, "vwap": [c - 0.5 for c in closes],
        "atr14": [1.0] * 40, "vol_z": [3.0] * 40}, index=idx)


def test_news_long_requires_gap_up_catalyst():
    strat = NewsBreakout()
    # Gap-DOWN shock + green bars must not produce a long.
    assert strat.on_bar(_news_ctx(gap_pct=-4.0, vol_z=3.0), "AAPL", _news_df()) is None
    # Weak volume participation: no trade even with a real gap.
    assert strat.on_bar(_news_ctx(gap_pct=4.0, vol_z=0.5), "AAPL", _news_df()) is None
    # Real catalyst: gap + volume + breakout structure trades.
    sig = strat.on_bar(_news_ctx(gap_pct=4.0, vol_z=3.0), "AAPL", _news_df())
    assert sig is not None and sig.action == SignalAction.ENTER_LONG


def test_events_distance_from_open_uses_day_open():
    idx = pd.date_range("2026-01-06 14:30", periods=10, freq="1min", tz="UTC")
    df = pd.DataFrame({"open": [100.0] * 9 + [109.0], "high": [110.0] * 10,
                       "low": [99.0] * 10, "close": [110.0] * 10,
                       "volume": [1000.0] * 10, "vwap": [105.0] * 10,
                       "atr14": [1.0] * 10, "vol_z": [0.0] * 10}, index=idx)
    _, facts = detect_event_and_facts("AAPL", df)
    assert facts.distance_from_open_pct == pytest.approx(10.0)


# --- VWAP reversion geometry -------------------------------------------------

def test_vwap_reversion_rejects_inverted_rr_and_volatile():
    strat = VwapReversion(enabled=True)
    idx = pd.date_range("2026-01-06 15:00", periods=10, freq="1min", tz="UTC")
    # Price 100, VWAP 100.2 (target 0.2), ATR 0.1 -> min_target check needs
    # 1.5*ATR=0.15 (passes) but stop cushion 0.45 makes R:R 0.44 (reject).
    df = pd.DataFrame({
        "open": [99.9] * 10, "high": [100.05] * 10, "low": [99.8] * 10,
        "close": [100.0] * 10, "volume": [1000.0] * 10, "vwap": [100.2] * 10,
        "atr14": [0.1] * 10, "vol_z": [0.0] * 10}, index=idx)
    facts = MarketFacts(distance_from_vwap_pct=-0.2, distance_from_open_pct=0.0,
                        distance_from_orb_pct=None, volume_z=0.0, gap_pct=0.0,
                        is_extended=False, is_rejected=True, is_accepted=False)
    ctx = StrategyContext(position=None, equity=100_000.0, regime=Regime.RANGE,
                          now=datetime(2026, 1, 6, 15, 10, tzinfo=UTC),
                          event_type=EventType.REVERSAL, facts=facts)
    assert strat.on_bar(ctx, "AAPL", df) is None


# --- daily-bar lookahead ------------------------------------------------------

@pytest.mark.asyncio
async def test_replay_daily_bar_is_partial_not_final():
    idx = pd.date_range("2026-01-06 14:30", periods=30, freq="1min", tz="UTC")
    frame = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0,
                          "close": 100.5, "volume": 1000.0}, index=idx)
    daily_idx = pd.DatetimeIndex([pd.Timestamp("2026-01-05", tz="UTC"),
                                  pd.Timestamp("2026-01-06", tz="UTC")])
    final_daily = pd.DataFrame(
        {"open": [90.0, 100.0], "high": [91.0, 130.0], "low": [89.0, 99.0],
         "close": [90.5, 129.0], "volume": [1e6, 9e6]}, index=daily_idx)

    class FakeReal:
        async def history(self, *a, **k):
            return final_daily

    replay = ReplayDataManager({"AAPL": frame}, FakeReal())
    replay.current_ts = idx[9]  # 09:39 ET
    out = await replay.history("AAPL", "1Day", idx[0], idx[-1])
    today = out.iloc[-1]
    assert today["close"] == pytest.approx(100.5)   # partial, not final 129
    assert today["high"] == pytest.approx(101.0)
    assert today["volume"] == pytest.approx(10_000.0)  # 10 bars so far


# --- decay-harvest parity in silent replay -----------------------------------

@pytest.mark.asyncio
async def test_decay_harvest_fires_in_silent_replay_with_rolling_frame():
    eng = object.__new__(TradingEngine)
    eng.silent = True
    eng.portfolio = SimpleNamespace(
        _lots={"AAPL": SimpleNamespace(
            entry_ts=datetime(2026, 1, 6, 15, 0, tzinfo=UTC),
            strategy="momentum", initial_risk_per_share=1.0)},
        update_peak_r=lambda *a: None, update_excursion=lambda *a: None)
    eng._peak_r, eng._banked_1r, eng._floor_requested = {'AAPL': 2.0}, set(), {}
    eng._trail_water = {}
    eng.settings = SimpleNamespace()
    eng.mode = "paper"
    eng.recent_orders = []
    from collections import deque
    eng.recent_orders = deque()
    eng.db = MagicMock()
    eng.broker = MagicMock()
    eng.broker.resize_protective_orders = AsyncMock()
    eng.broker.submit = AsyncMock(return_value=MagicMock())
    eng.broker.update_stop_loss = AsyncMock(return_value=True)
    eng.broker.close_position = AsyncMock()
    eng._drain_fills = AsyncMock()
    # Decaying tape: lower highs, volume fade, RSI extreme, VWAP stretch.
    n = 30
    idx = pd.date_range("2026-01-06 15:00", periods=n, freq="1min", tz="UTC")
    closes = [101.0 + i * 0.1 for i in range(25)] + [103.5 - i * 0.42 for i in range(5)]
    frame = pd.DataFrame({
        "open": closes, "high": [c + 0.1 for c in closes],
        "low": [c - 0.1 for c in closes], "close": closes,
        "volume": [100_000.0] * 27 + [10_000.0] * 3,
        "vwap": [98.5] * n, "atr14": [1.0] * n, "rsi14": [80.0] * n}, index=idx)
    eng.data = SimpleNamespace(frame=lambda *a, **k: frame)
    pos = Position(symbol="AAPL", qty=100, avg_entry_price=100.0,
                   market_price=101.4, stop_loss=99.0)
    # new_closed carries only the fresh bar (live + replay reality).
    await eng._protect_open_winners(
        [pos], {"AAPL": frame.iloc[[-1]]},
        now=datetime(2026, 1, 6, 15, 30, tzinfo=UTC))
    # Peak was ~2R, now 0.6R with high decay -> tranche banked, runner rides.
    assert eng.broker.submit.called


# --- settings integrity --------------------------------------------------------

class _FakeDB:
    def __init__(self, settings=None):
        self.settings = settings or {}

    def get_setting(self, key, mode=None):
        return self.settings.get((mode, key))

    def set_setting(self, key, value, mode=None):
        self.settings[(mode, key)] = value


def _preset_file(tmp_path, payload):
    payload.setdefault("content_hash", preset_hash(payload))
    path = tmp_path / "preset.json"
    path.write_text(json.dumps(payload))
    return path


def test_preset_import_rejects_mode_mismatch_and_bad_ranges(tmp_path):
    db = _FakeDB()
    demo = _preset_file(tmp_path, {"mode": "demo", "risk_config": {"min_price": 5.0}})
    assert import_active_preset(db, "paper", demo) is None
    assert db.settings == {}
    bad = _preset_file(tmp_path, {"mode": "paper",
                                  "risk_config": {"risk_per_trade_pct": 500.0}})
    assert import_active_preset(db, "paper", bad) is None
    typo = _preset_file(tmp_path, {"mode": "paper",
                                   "risk_config": {"max_open_position": 12}})
    assert validate_preset(json.loads(typo.read_text()))


def test_demo_export_never_clobbers_preset(tmp_path):
    path = tmp_path / "preset.json"
    path.write_text('{"mode": "paper", "keep": true}')
    db = _FakeDB({("demo", "risk_config"): {}})
    export_active_preset(db, "demo", path)
    assert json.loads(path.read_text())["keep"] is True


def test_seed_preset_wins_by_default_paper(tmp_path, monkeypatch):
    payload = {"mode": "paper", "risk_config": {"min_price": 5.0,
                                                "max_open_positions": 12},
               "strategies": {}, "pinned_symbols": [], "gemini_settings": {}}
    path = _preset_file(tmp_path, payload)
    monkeypatch.setenv("ALPHADESK_PRESET_PATH", str(path))
    db = _FakeDB({("paper", "risk_config"): {"min_price": 0.1,
                                             "max_open_positions": 20}})
    monkeypatch.delenv("AUTO_SYNC_SETTINGS_FROM_PRESET", raising=False)
    seed_or_sync_settings(db, "paper")
    # Preset wins by default for paper (stale DB must not override).
    assert db.get_setting("risk_config", mode="paper")["min_price"] == 5.0
    monkeypatch.setenv("AUTO_SYNC_SETTINGS_FROM_PRESET", "false")
    db.settings[("paper", "risk_config")] = {"min_price": 0.1, "max_open_positions": 20}
    seed_or_sync_settings(db, "paper")
    assert db.get_setting("risk_config", mode="paper")["min_price"] == 0.1  # explicit opt-out
    monkeypatch.setenv("AUTO_SYNC_SETTINGS_FROM_PRESET", "true")
    seed_or_sync_settings(db, "paper")
    assert db.get_setting("risk_config", mode="paper")["min_price"] == 5.0
    assert db.get_setting("preset_hash", mode="paper") == preset_hash(payload)
