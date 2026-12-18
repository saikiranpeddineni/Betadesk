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
        if "gemini-3-flash-preview" in url:
            raise httpx.ReadTimeout("primary hang")
        return ok

    c = GeminiAgentCouncil(api_key="k", model="gemini-3-flash-preview", timeout_sec=8.0, enabled=True)
    sig = Signal(symbol="SPY", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="orb", price=100.8, stop_loss=99.8)
    with patch.object(httpx.AsyncClient, "post", fake_post):
        dec = await c.evaluate_entry(sig, "SPY", _sample_df())
    assert dec.verdict == "APPROVED"
    assert len(seen) == 2
    # 8.0s wall-clock budget sliced across 2 models leaves ~half per attempt (allow CPU load jitter)
    assert 2.0 <= seen[0] <= 4.2
    assert seen[1] >= 1.5
    cd1 = c._model_cooldown["gemini-3-flash-preview"] - time.time()
    c._model_cooldown.pop("gemini-3-flash-preview", None)
    with patch.object(httpx.AsyncClient, "post", fake_post):
        await c.evaluate_entry(sig, "SPY", _sample_df())
    cd2 = c._model_cooldown["gemini-3-flash-preview"] - time.time()
    assert cd2 > cd1 + 45.0
    await c.close()


@pytest.mark.asyncio
async def test_gemini_degraded_outage_honors_recent_live_rejection():
    rej = MagicMock(status_code=200)
    rej.json = MagicMock(return_value={
        "candidates": [{"content": {"parts": [{"text": '{"verdict":"REJECTED","confidence":0.95,"trap_risk":"HIGH","reason":"Parabolic exhaustion","recommended_size_multiplier":0.0}'}]}}],
    })
    c = GeminiAgentCouncil(api_key="k", model="gemini-3-flash-preview", timeout_sec=8.0, enabled=True)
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
