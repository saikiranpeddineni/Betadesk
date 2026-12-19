"""Regression tests for Friday 2026-12-18 loss remediations."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Regime, Signal, SignalAction
from app.risk.manager import AccountContext, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.bear_momentum import BearMomentum
from app.strategies.momentum import MomentumCross
from app.strategies.trend_pullback import TrendPullback

ET = ZoneInfo("America/New_York")


def _sample_df() -> pd.DataFrame:
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    idx = [now + timedelta(minutes=i) for i in range(30)]
    return pd.DataFrame({
        "open": [100.0] * 30,
        "high": [101.0] * 30,
        "low": [99.5] * 30,
        "close": [100.8] * 30,
        "volume": [50000.0] * 30,
        "vwap": [100.2] * 30,
        "atr14": [0.5] * 30,
        "vol_z": [1.8] * 30,
        "rsi14": [60.0] * 30,
        "ema9": [100.6] * 30,
        "ema20": [100.3] * 30,
    }, index=idx)


def _bear_df(rth_open: float = 100.0, close: float = 103.0) -> pd.DataFrame:
    n = 40
    idx = pd.date_range(start=pd.Timestamp("2026-12-18 09:30", tz=ET), periods=n, freq="1min")
    opens = [rth_open] + [close + 0.1] * (n - 1)
    closes = [rth_open + 0.2] + [close] * (n - 1)
    return pd.DataFrame({
        "open": opens,
        "high": [max(rth_open, close) + 0.6] * n,
        "low": [min(rth_open, close) - 0.6] * n,
        "close": closes,
        "volume": [50_000.0] * n,
        "ema9": [close + 0.6] * (n - 1) + [close + 0.4],
        "ema20": [close + 0.5] * n,
        "ema50": [close + 0.8] * n,
        "vwap": [close + 1.0] * n,
        "atr14": [0.5] * n,
        "vol_z": [1.5] * n,
        "macd_hist": [-0.1] * (n - 1) + [-0.2],
        "rsi14": [40.0] * n,
        "er20": [0.5] * n,
    }, index=idx)


def _mom_short_df(rth_open: float = 100.0, close: float = 103.0) -> pd.DataFrame:
    n = 40
    idx = pd.date_range(start=pd.Timestamp("2026-12-18 09:30", tz=ET), periods=n, freq="1min")
    opens = [rth_open] + [close + 0.1] * (n - 1)
    closes = [rth_open + 0.2] + [close] * (n - 1)
    return pd.DataFrame({
        "open": opens,
        "high": [max(rth_open, close) + 0.6] * n,
        "low": [min(rth_open, close) - 0.6] * n,
        "close": closes,
        "volume": [50_000.0] * n,
        "ema9": [close + 0.6] * (n - 1) + [close + 0.4],
        "ema20": [close + 0.5] * n,
        "ema50": [close + 0.8] * n,
        "vwap": [close + 1.0] * n,
        "atr14": [0.5] * n,
        "vol_z": [1.5] * n,
        "macd_hist": [-0.1] * (n - 1) + [-0.2],
        "rsi14": [40.0] * n,
        "er20": [0.5] * n,
    }, index=idx)


@pytest.mark.asyncio
async def test_gemini_cascade_slices_timeout_and_escalates_cooldown():
    seen: list[float] = []
    ok = MagicMock(status_code=200)
    ok.json = MagicMock(return_value={
        "candidates": [{"content": {"parts": [{"text": '{"verdict":"APPROVED","confidence":0.9,"trap_risk":"LOW","reason":"ok","recommended_size_multiplier":1.0}'}]}}],
    })

    async def fake_post(self_c, url, json=None, headers=None, timeout=None):
        seen.append(float(timeout or 0.0))
        if "gemini-3.1-flash-lite" in url:
            raise httpx.ReadTimeout("primary hang")
        return ok

    c = GeminiAgentCouncil(api_key="k", model="gemini-3.1-flash-lite", timeout_sec=8.0, enabled=True)
    sig = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="orb", price=100.8, stop_loss=99.8)
    with patch.object(httpx.AsyncClient, "post", fake_post):
        dec = await c.evaluate_entry(sig, "SPY", _sample_df())
    assert dec.verdict == "APPROVED"
    assert len(seen) == 2
    # 8.0s wall-clock budget sliced across 2 models leaves ~half per attempt (allow CPU load jitter)
    assert 2.0 <= seen[0] <= 4.2
    assert seen[1] >= 1.5
    cd1 = c._model_cooldown["gemini-3.1-flash-lite"] - time.time()
    c._model_cooldown.pop("gemini-3.1-flash-lite", None)
    with patch.object(httpx.AsyncClient, "post", fake_post):
        await c.evaluate_entry(sig, "SPY", _sample_df())
    cd2 = c._model_cooldown["gemini-3.1-flash-lite"] - time.time()
    assert cd2 > cd1 + 45.0
    await c.close()


@pytest.mark.asyncio
async def test_gemini_degraded_outage_honors_recent_live_rejection():
    rej = MagicMock(status_code=200)
    rej.json = MagicMock(return_value={
        "candidates": [{"content": {"parts": [{"text": '{"verdict":"REJECTED","confidence":0.95,"trap_risk":"HIGH","reason":"Parabolic exhaustion","recommended_size_multiplier":0.0}'}]}}],
    })
    c = GeminiAgentCouncil(api_key="k", model="gemini-3.1-flash-lite", timeout_sec=8.0, enabled=True)
    sig = Signal(symbol="IREN", action=SignalAction.ENTER_LONG, confidence=0.8, strategy="orb", price=100.8, stop_loss=99.8)
    with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=rej)):
        live_dec = await c.evaluate_entry(sig, "IREN", _sample_df())
    assert live_dec.council_rejected is True
    # Outage fallback must NOT override fresh live veto on IREN orb long
    with patch.object(httpx.AsyncClient, "post", AsyncMock(side_effect=httpx.ReadTimeout("down"))):
        out_dec = await c.evaluate_entry(sig, "IREN", _sample_df())
    assert out_dec.verdict == "REJECTED" and out_dec.council_rejected is True
    await c.close()


def test_bear_momentum_blocks_counter_spy_and_green_above_open_shorts():
    df_green = _bear_df(rth_open=100.0, close=103.0)  # +3% above RTH open (CRWV/ANET pattern)
    ctx_above = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="above", spy_regime=Regime.RANGE,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    strat = BearMomentum(params={"block_counter_spy_vwap": True, "block_short_above_open_pct": 0.5})
    assert strat.on_bar(ctx_above, "CRWV", df_green) is None

    # Idiosyncratic breakdown (rs <= 0.35) bypasses both guards
    ctx_weak = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="above", spy_regime=Regime.RANGE, rs_score=0.25,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    assert strat.on_bar(ctx_weak, "WEAK", df_green) is not None

    # Red stock when SPY is below VWAP passes normally
    df_red = _bear_df(rth_open=100.0, close=98.0)
    ctx_below = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_DOWN,
        spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    assert strat.on_bar(ctx_below, "AMD", df_red) is not None

    # Above-open guard alone blocks green stocks even when SPY is neutral
    ctx_neut = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    assert BearMomentum(params={"block_short_above_open_pct": 0.5}).on_bar(ctx_neut, "ANET", df_green) is None


def test_momentum_blocks_counter_spy_and_green_above_open_shorts():
    df_green = _mom_short_df(rth_open=100.0, close=102.0)
    ctx_above = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.VOLATILE,
        spy_vwap_bias="above", spy_regime=Regime.TREND_UP,
        now=datetime(2026, 12, 18, 10, 33, tzinfo=ET),
    )
    strat = MomentumCross(params={"block_counter_spy_vwap": True, "block_short_above_open_pct": 0.5})
    assert strat.on_bar(ctx_above, "AMD", df_green) is None

    df_red = _mom_short_df(rth_open=100.0, close=98.0)
    assert strat.on_bar(ctx_above, "AMD", df_red) is None  # blocked by SPY > VWAP

    ctx_below = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_DOWN,
        spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN,
        now=datetime(2026, 12, 18, 10, 33, tzinfo=ET),
    )
    assert strat.on_bar(ctx_below, "AMD", df_red) is not None


def test_risk_manager_enforce_strategy_streak_cooldown():
    clock = MarketClock()
    now = datetime(2026, 12, 18, 15, 30, tzinfo=UTC)
    cfg = RiskConfig(enforce_strategy_streak_cooldown=True, strategy_consecutive_loss_limit=2, strategy_cooldown_minutes=20)
    rm = RiskManager(cfg, clock)
    rm.strategy_consecutive_losses["bear_momentum"] = 4
    rm.strategy_cooldowns["bear_momentum"] = now + timedelta(minutes=15)
    sig_bm = Signal(symbol="WULF", action=SignalAction.ENTER_SHORT, confidence=0.8, strategy="bear_momentum", price=10.5)
    sig_orb = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.8, strategy="orb", price=720.0)
    d_bm = rm.is_entry_permitted(sig_bm, now=now)
    d_orb = rm.is_entry_permitted(sig_orb, now=now)
    assert not d_bm.approved and "strategy cooldown" in d_bm.reason.lower()
    assert d_orb.approved


@pytest.mark.asyncio
async def test_engine_enforce_regime_quarantine_flag():
    from app.core.engine import TradingEngine
    from app.ai.regime import DynamicMarketRegimeEngine

    def _make_eng(enforce: bool):
        eng = object.__new__(TradingEngine)
        eng.mode = "paper"
        eng._peak_r = {}
        eng._trail_water = {}
        eng._scaled_out_symbols = set()
        eng._regimes = {"SPY": Regime.VOLATILE}
        eng._daily_sma20 = {}
        eng._mover_meta = {}
        eng._last_exits = {}
        eng._session_trade_map = MagicMock(return_value={})
        eng.insights = MagicMock()
        eng.insights.on_regime_change = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
        eng.publish = MagicMock()
        eng._drain_fills = AsyncMock()
        eng.clock = MagicMock(session_date=lambda dt: "2026-12-18")
        eng.risk_config = RiskConfig(enforce_regime_quarantine=enforce)
        eng.risk = SimpleNamespace(
            config=eng.risk_config,
            participation=MagicMock(),
        )
        eng.dynamic_regime_engine = MagicMock(spec=DynamicMarketRegimeEngine)
        eng.dynamic_regime_engine.detect_macro_market_condition = MagicMock(return_value=("HIGH_VOLATILITY", {}))
        eng.dynamic_regime_engine.is_strategy_quarantined = MagicMock(return_value=True)
        eng.data = MagicMock()
        eng.broker = MagicMock()
        eng.pipeline = MagicMock()
        df = _mom_short_df(rth_open=100.0, close=98.0)
        eng.data.frame = MagicMock(return_value=df)
        sig = Signal(symbol="AMD", action=SignalAction.ENTER_SHORT, confidence=0.8, strategy="momentum", price=98.0, stop_loss=99.0, dynamic_size_multiplier=1.0)
        mock_strat = MagicMock()
        mock_strat.enabled = True
        mock_strat.name = "momentum"
        mock_strat.entry_window_ok = MagicMock(return_value=True)
        mock_strat.on_bar = MagicMock(return_value=sig)
        eng.strategies = [mock_strat]
        eng._handle_entries = AsyncMock()
        eng._current_position = AsyncMock(return_value=None)
        eng._spy_df = MagicMock(return_value=df)
        return eng, sig

    now = datetime(2026, 12, 18, 15, 33, tzinfo=UTC)
    eng_on, _ = _make_eng(True)
    await eng_on._evaluate_symbol("AMD", None, 100_000.0, now)
    eng_on._handle_entries.assert_not_called()
    eng_on.risk.participation.note_gate_rejection.assert_called_once()

    eng_off, sig_off = _make_eng(False)
    await eng_off._evaluate_symbol("AMD", None, 100_000.0, now)
    assert sig_off.dynamic_size_multiplier == pytest.approx(0.50)
    eng_off._handle_entries.assert_called_once()


def _mom_long_df(rth_open: float = 100.0, close: float = 102.0) -> pd.DataFrame:
    n = 40
    idx = pd.date_range(start=pd.Timestamp("2026-12-18 09:30", tz=ET), periods=n, freq="1min")
    return pd.DataFrame({
        "open": [rth_open] + [close - 0.1] * (n - 1),
        "high": [max(rth_open, close) + 0.6] * n,
        "low": [min(rth_open, close) - 0.6] * n,
        "close": [rth_open - 0.2] + [close] * (n - 1),
        "volume": [50_000.0] * n,
        "ema9": [close - 0.6] * (n - 1) + [close - 0.4],
        "ema20": [close - 0.5] * n,
        "ema50": [close - 0.8] * n,
        "vwap": [close - 1.0] * n,
        "atr14": [0.5] * n,
        "vol_z": [1.5] * n,
        "macd_hist": [0.1] * (n - 1) + [0.2],
        "rsi14": [60.0] * n,
        "er20": [0.5] * n,
    }, index=idx)


def _tp_df(is_long: bool) -> pd.DataFrame:
    idx = pd.date_range(
        start=pd.Timestamp("2026-12-18 09:30", tz=ET),
        end=pd.Timestamp("2026-12-18 10:45", tz=ET),
        freq="1min",
    )
    n = len(idx)
    if is_long:
        return pd.DataFrame({
            "open": [100.1] * n,
            "high": [100.6] * n,
            "low": [99.8] * n,
            "close": [100.3] * n,
            "volume": [40_000.0] * n,
            "ema9": [100.2] * n,
            "ema20": [100.0] * n,
            "ema50": [99.5] * n,
            "vwap": [99.9] * n,
            "atr14": [0.5] * n,
            "vol_z": [0.3] * n,
            "rsi14": [52.0] * n,
            "er20": [0.5] * n,
        }, index=idx)
    return pd.DataFrame({
        "open": [99.9] * n,
        "high": [100.2] * n,
        "low": [99.4] * n,
        "close": [99.7] * n,
        "volume": [40_000.0] * n,
        "ema9": [99.8] * n,
        "ema20": [100.0] * n,
        "ema50": [100.5] * n,
        "vwap": [100.1] * n,
        "atr14": [0.5] * n,
        "vol_z": [0.3] * n,
        "rsi14": [48.0] * n,
        "er20": [0.5] * n,
    }, index=idx)


def test_momentum_blocks_counter_spy_long_unless_leader():
    df_l = _mom_long_df()
    strat = MomentumCross(params={"block_counter_spy_vwap_long": True})
    ctx_below = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.VOLATILE,
        spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    assert strat.on_bar(ctx_below, "NVDA", df_l) is None

    ctx_leader = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.VOLATILE,
        spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN, rs_score=0.72,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    assert strat.on_bar(ctx_leader, "NVDA", df_l) is not None

    ctx_above = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_UP,
        spy_vwap_bias="above", spy_regime=Regime.TREND_UP,
        now=datetime(2026, 12, 18, 10, 9, tzinfo=ET),
    )
    assert strat.on_bar(ctx_above, "NVDA", df_l) is not None


def test_trend_pullback_blocks_counter_spy_unless_idiosyncratic():
    strat = TrendPullback(params={"block_counter_spy_vwap": True})
    df_l = _tp_df(True)
    df_s = _tp_df(False)
    now_et = datetime(2026, 12, 18, 10, 45, tzinfo=ET)

    assert strat.on_bar(StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN, now=now_et,
    ), "META", df_l) is None
    assert strat.on_bar(StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="below", spy_regime=Regime.TREND_DOWN, rs_score=0.70, now=now_et,
    ), "META", df_l) is not None
    assert strat.on_bar(StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="above", spy_regime=Regime.TREND_UP, now=now_et,
    ), "AMD", df_s) is None
    assert strat.on_bar(StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="above", spy_regime=Regime.TREND_UP, rs_score=0.30, now=now_et,
    ), "AMD", df_s) is not None


def test_bear_momentum_skips_10am_reversal_window():
    def _df_at(hh: int, mm: int) -> pd.DataFrame:
        idx = pd.date_range(
            start=pd.Timestamp("2026-12-18 09:30", tz=ET),
            end=pd.Timestamp(f"2026-12-18 {hh:02d}:{mm:02d}", tz=ET),
            freq="1min",
        )
        n = len(idx)
        return pd.DataFrame({
            "open": [100.0] + [98.1] * (n - 1),
            "high": [100.6] * n,
            "low": [97.4] * n,
            "close": [100.2] + [98.0] * (n - 1),
            "volume": [50_000.0] * n,
            "ema9": [98.6] * (n - 1) + [98.4],
            "ema20": [98.5] * n,
            "ema50": [98.8] * n,
            "vwap": [99.0] * n,
            "atr14": [0.5] * n,
            "vol_z": [1.5] * n,
            "macd_hist": [-0.1] * (n - 1) + [-0.2],
            "rsi14": [40.0] * n,
            "er20": [0.5] * n,
        }, index=idx)

    strat = BearMomentum(params={"skip_10am_reversal": True})
    ctx_base = lambda hh, mm: StrategyContext(
        position=None, equity=100_000.0, regime=Regime.RANGE,
        spy_vwap_bias="below", spy_regime=Regime.RANGE,
        now=datetime(2026, 12, 18, hh, mm, tzinfo=ET),
    )
    assert strat.on_bar(ctx_base(9, 59), "AMD", _df_at(9, 59)) is not None
    assert strat.on_bar(ctx_base(10, 0), "CRWV", _df_at(10, 0)) is None
    assert strat.on_bar(ctx_base(10, 29), "ANET", _df_at(10, 29)) is None
    assert strat.on_bar(ctx_base(10, 30), "OK", _df_at(10, 30)) is not None


def test_risk_manager_orb_long_min_eff_quality():
    clock = MarketClock()
    cfg = RiskConfig(
        orb_long_min_eff_quality=0.50,
        max_stop_pct=2.5,
        min_avg_dollar_volume=25_000.0,
        entry_block_windows="09:30-09:45",
        min_reward_risk=1.0,
        risk_per_trade_pct=0.5,
        max_dollar_risk=500.0,
        max_position_pct=20.0,
        max_open_positions=12,
        max_daily_trades=60,
    )
    rm = RiskManager(cfg, clock)
    ctx = AccountContext(
        equity=100_000.0, cash=100_000.0, positions=[], day_pnl=0.0,
        session_start_equity=100_000.0, peak_equity=100_000.0,
        day_trades_today=0, session_peak_equity=100_000.0,
        is_paper=True, buying_power=100_000.0,
    )
    now_r = datetime(2026, 12, 18, 15, 13, tzinfo=UTC)
    bars = pd.DataFrame({
        "open": [10.4] * 44,
        "high": [10.6] * 44,
        "low": [10.2] * 44,
        "close": [10.5] * 44,
        "volume": [50_000.0] * 44,
        "atr14": [0.2] * 44,
        "vwap": [10.3] * 44,
    }, index=pd.date_range(start=pd.Timestamp("2026-12-18 09:30", tz=ET), end=pd.Timestamp("2026-12-18 10:13", tz=ET), freq="1min"))

    sig_l_weak = Signal(symbol="CIFR", action=SignalAction.ENTER_LONG, confidence=0.75, strategy="orb", price=10.5, stop_loss=10.3, scale_out_target=10.9)
    sig_l_ok = Signal(symbol="HUT", action=SignalAction.ENTER_LONG, confidence=0.75, strategy="orb", price=10.5, stop_loss=10.3, scale_out_target=10.9)
    sig_l_hi = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.80, strategy="orb", price=10.5, stop_loss=10.3, scale_out_target=10.9)
    sig_s_low = Signal(symbol="LRCX", action=SignalAction.ENTER_SHORT, confidence=0.75, strategy="orb", price=10.5, stop_loss=10.7, scale_out_target=10.1)

    with patch.object(rm, "learned_quality_multiplier", return_value=0.495), patch.object(rm, "reentry_factor", return_value=1.0):
        d_weak = rm.evaluate_entry(sig_l_weak, ctx, bars, now=now_r)
    with patch.object(rm, "learned_quality_multiplier", return_value=0.528), patch.object(rm, "reentry_factor", return_value=1.0):
        d_ok = rm.evaluate_entry(sig_l_ok, ctx, bars, now=now_r)
    with patch.object(rm, "learned_quality_multiplier", return_value=0.835), patch.object(rm, "reentry_factor", return_value=1.0):
        d_hi = rm.evaluate_entry(sig_l_hi, ctx, bars, now=now_r)
    with patch.object(rm, "learned_quality_multiplier", return_value=0.30), patch.object(rm, "reentry_factor", return_value=1.0):
        d_short = rm.evaluate_entry(sig_s_low, ctx, bars, now=now_r)

    assert not d_weak.approved and "orb long effective quality" in d_weak.reason.lower()
    assert d_ok.approved
    assert d_hi.approved
    assert d_short.approved


@pytest.mark.asyncio
async def test_alpaca_close_position_waits_for_held_orders_release():
    from app.brokers.alpaca import AlpacaBroker

    b = object.__new__(AlpacaBroker)
    b._ensure_state = lambda: None
    b._meta = {}
    b._order_leg = {}
    b._emitted_qty = {}
    b._known_positions = {"NOK": 1118.0}
    b._symbol_strategies = {"NOK": "orb"}
    b._symbol_meta = {}
    b._working_entry_ids = set()
    b._order_parent_ids = {}
    b._trail_meta = {}
    b._position_meta = {}

    state = {"polls": 0, "close_calls": 0}

    def get_orders(req):
        state["polls"] += 1
        return [SimpleNamespace(id="stop-1", symbol="NOK")] if state["polls"] <= 2 else []

    def close_pos(sym):
        state["close_calls"] += 1
        if state["polls"] <= 2:
            raise RuntimeError('{"code":40310000,"held_for_orders":"1118"}')
        return SimpleNamespace(
            id="close-1", symbol=sym, side="sell", qty=1118, filled_qty=0,
            filled_avg_price=None, type="market", status="accepted",
            limit_price=None, stop_price=None, submitted_at=None,
            filled_at=None, client_order_id="s_orb_1", legs=None,
        )

    cli = MagicMock()
    cli.get_orders.side_effect = get_orders
    cli.cancel_order_by_id.return_value = None
    cli.get_open_position.return_value = SimpleNamespace(qty="1118", qty_available="0")
    cli.close_position.side_effect = close_pos
    b._client = cli

    ord_out = await b.close_position("NOK", reason="end of day")
    assert ord_out is not None and ord_out.symbol == "NOK"
    assert state["close_calls"] == 1


@pytest.mark.asyncio
async def test_entry_telemetry_roundtrips_order_to_traderecord():
    from collections import deque
    from app.brokers.base import Fill
    from app.core.domain import Order, OrderRequest, OrderSide, OrderStatus, OrderType
    from app.core.engine import TradingEngine
    from app.portfolio.tracker import PortfolioTracker
    from app.risk.manager import RiskDecision

    eng = object.__new__(TradingEngine)
    eng.mode = "paper"
    eng.silent = True
    eng.clock = MagicMock(session_date=lambda dt: "2026-12-18")
    eng.recent_orders = deque(maxlen=50)
    eng.strategies = []
    eng._regimes = {"SPY": Regime.TREND_UP}
    eng._spy_vwap_bias = "above"
    eng._mover_meta = {"SPY": {"rs_score": 0.73}}
    eng._session_ticker_losses = {}
    eng._recent_entries = []
    eng._gemini_circuit_cooldown = 0.0
    eng._active_stops = {}
    eng._scale_out_targets = {}
    eng._scale_out_fired = set()
    eng._note_entry_results = MagicMock()
    eng._persist_runtime_state = MagicMock()
    eng.orders_payload = MagicMock(return_value=[])
    eng._build_entry_ctx = AsyncMock(return_value=SimpleNamespace(equity=100_000.0, cash=100_000.0, positions=[]))
    eng.risk_config = RiskConfig(allow_gemini_hard_reject=True, max_dollar_risk=500.0)
    eng.insights = MagicMock()
    eng.publish = MagicMock()
    eng.scanner = None
    eng.gemini_council = None
    eng.pipeline = MagicMock()
    eng.pipeline.process = MagicMock(side_effect=lambda sym, frame, ents, reg, strategies=None: (list(ents), []))
    eng._current_position = AsyncMock(return_value=None)
    eng.portfolio = PortfolioTracker()
    eng.db = MagicMock()
    eng.broker = MagicMock()
    eng.broker.submit = AsyncMock(side_effect=lambda req: Order(
        id="ord-1", symbol=req.symbol, side=req.side, qty=req.qty,
        order_type=req.order_type, limit_price=req.limit_price,
        stop_loss=req.stop_loss, strategy=req.strategy, reason=req.reason,
        status=OrderStatus.SUBMITTED,
    ))
    eng.risk = MagicMock()
    eng.risk.config = eng.risk_config
    eng.risk.evaluate_entry = MagicMock(return_value=RiskDecision(
        approved=True, reason="ok",
        order=OrderRequest(
            symbol="SPY", side=OrderSide.BUY, qty=10,
            order_type=OrderType.MARKET, limit_price=101.0,
            stop_loss=100.0, strategy="orb", reason="orb long",
        ),
    ))
    idx = pd.date_range(start=pd.Timestamp("2026-12-18 09:30", tz=ET), periods=30, freq="1min")
    df = pd.DataFrame({
        "open": [100.0] * 30, "high": [101.5] * 30, "low": [99.5] * 30,
        "close": [101.0] * 30, "volume": [50_000.0] * 30, "vwap": [100.0] * 30,
        "atr14": [0.5] * 30, "rsi14": [62.0] * 30, "rsi2": [80.0] * 30,
        "ema9": [100.8] * 30, "ema20": [100.4] * 30, "ema50": [99.9] * 30,
        "er20": [0.45] * 30, "macd_hist": [0.12] * 30, "vol_z": [1.85] * 30,
    }, index=idx)
    eng._spy_df = MagicMock(return_value=df)
    sig = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.82, strategy="orb", price=101.0, stop_loss=100.0)
    now = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)
    await eng._handle_entries("SPY", [sig], df, Regime.TREND_UP, now, spy_regime=Regime.TREND_UP, spy_vwap_bias="above")
    saved = eng.recent_orders[0]
    assert saved.vol_z == 1.85 and saved.ext_vwap_atr == 2.0
    assert saved.features["rs_score"] == 0.73 and saved.features["spy_above_vwap"] == 1.0
    eng.portfolio.on_fill(Fill(order_id="ord-1", symbol="SPY", side=OrderSide.BUY, qty=10, price=101.0, commission=0.0, ts=now, strategy="orb"))
    eng.portfolio.note_stop("SPY", 100.0)
    eng.portfolio.note_telemetry("SPY", {"vol_z": saved.vol_z, "ext_vwap_atr": saved.ext_vwap_atr, "features": saved.features})
    tr = eng.portfolio.on_fill(Fill(order_id="ord-2", symbol="SPY", side=OrderSide.SELL, qty=10, price=102.0, commission=0.0, ts=now, strategy="orb", reason="take_profit"))
    dumped = tr.model_dump(mode="json")
    assert dumped["vol_z"] == 1.85 and dumped["ext_vwap_atr"] == 2.0 and dumped["features"]["ema9"] == 100.8


def test_bar_cache_read_filters_ms_epoch(tmp_path):
    import sqlite3
    from app.data.store import BarCache

    dbp = tmp_path / "cache.db"
    bc = BarCache(dbp)
    valid_ts = int(datetime(2026, 8, 25, 14, 0, tzinfo=UTC).timestamp())
    raw = sqlite3.connect(str(dbp))
    try:
        raw.execute("INSERT INTO bars VALUES ('alpaca','TST','1Min',?,10,11,9,10.5,1000)", (valid_ts,))
        raw.execute("INSERT INTO bars VALUES ('alpaca','TST','1Min',?,10,11,9,10.5,1000)", (valid_ts * 1000,))
        raw.commit()
    finally:
        raw.close()
    assert len(bc.query("TST", "1Min", provider="alpaca")) == 1
    assert bc.coverage("TST", "1Min", provider="alpaca")[1].year == 2026
    bc.close()


def test_signal_model_refuses_volatility_proxy_model(tmp_path):
    import numpy as np
    from app.ai.features import FEATURE_COLUMNS
    from app.ai.model import SignalModel

    rng = np.random.default_rng(11)
    n_rows = 600
    idx = pd.date_range("2026-10-01 13:30", periods=n_rows, freq="1min", tz="UTC")
    X_s = pd.DataFrame(np.zeros((n_rows, len(FEATURE_COLUMNS))), index=idx, columns=FEATURE_COLUMNS)
    y_vals = np.array([0 if i % 3 == 0 else (1 if rng.random() > 0.5 else -1) for i in range(n_rows)])
    y_s = pd.Series(y_vals, index=idx)
    fake_clf = MagicMock()
    fake_clf.classes_ = np.array([-1, 0, 1])
    fake_clf.fit = MagicMock(return_value=fake_clf)
    fake_clf.predict = MagicMock(side_effect=lambda arr: np.zeros(len(arr), dtype=int))
    fake_clf.predict_proba = MagicMock(side_effect=lambda arr: np.array([
        [0.05, 0.90, 0.05] if v == 0 else [0.475, 0.05, 0.475] for v in y_vals[-len(arr):]
    ]))
    bars = pd.DataFrame({"open": [100.0] * (n_rows + 30), "high": [100.5] * (n_rows + 30), "low": [99.5] * (n_rows + 30), "close": [100.2] * (n_rows + 30), "volume": [10000.0] * (n_rows + 30)}, index=pd.date_range("2026-10-01 13:30", periods=n_rows + 30, freq="1min", tz="UTC"))
    with patch("app.ai.model.build_training_set", return_value=(X_s, y_s)), \
            patch("sklearn.ensemble.HistGradientBoostingClassifier", return_value=fake_clf):
        res = SignalModel(tmp_path).train({"TST": bars}, horizon_bars=15, threshold_pct=0.25)
    assert res["promoted"] is False and "Directional AUC" in res["promotion_refused"]
    assert res["validation_directional_auc"] == 0.50 and res["validation_volatility_auc"] == 1.0


def test_risk_manager_use_ml_in_sizing_flag():
    clock = MarketClock()
    sig_lo = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.75, strategy="orb", price=100.0, ml_probability=0.20, regime=Regime.TREND_UP)
    sig_hi = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.75, strategy="orb", price=100.0, ml_probability=0.80, regime=Regime.TREND_UP)
    rm_off = RiskManager(RiskConfig(use_ml_in_sizing=False), clock)
    rm_on = RiskManager(RiskConfig(use_ml_in_sizing=True), clock)
    assert rm_off.learned_quality_multiplier(sig_lo, None, None) == rm_off.learned_quality_multiplier(sig_hi, None, None)
    assert rm_on.learned_quality_multiplier(sig_hi, None, None) > rm_on.learned_quality_multiplier(sig_lo, None, None)
