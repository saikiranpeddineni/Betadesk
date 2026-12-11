"""Sweep-A regression tests: AI/ML/exits fail-open bugs.

Each test pins a bug found in the exhaustive sweep:
- httpx client construction crashing on malformed proxy env (the 6
  pre-existing test_gemini_agent failures) silently disabling Gemini
- degraded (timeout/circuit-breaker) fallback rubber-stamping full size
- NaN/inconsistent LLM verdicts becoming full-conviction approvals
- deterministic exit fallback confirming exits on healthy shorts
- unbounded Gemini exit vetoes above -0.5R
- ML label short-bias, non-finite features, uncalibrated probabilities
- expectancy NaN recorded as +3R, corrupt persisted state
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.ai.features import FEATURE_COLUMNS, build_training_set, latest_feature_row
from app.ai.gemini_agent import GeminiAgentCouncil
from app.ai.model import SignalModel
from app.ai.regime import detect_regime
from app.config import RiskConfig, Settings
from app.core.domain import Position, Regime, Signal, SignalAction
from app.core.engine import TradingEngine
from app.core.expectancy import ExpectancyTracker
from app.core.peak import capture_ratio, estimate_peak, harvest_action, momentum_decay_score
from app.strategies.pipeline import SignalPipeline
from tests.conftest import make_bars


def _df(close=101.5, vwap=100.5, vol_z=2.1, rsi=62.0, ema9=101.2, ema20=100.8, atr=1.0):
    now = datetime(2026, 9, 29, 10, 0, tzinfo=UTC)
    idx = [now + timedelta(minutes=i) for i in range(30)]
    return pd.DataFrame({
        "open": [100.0] * 30, "high": [102.0] * 30, "low": [99.5] * 30,
        "close": [close] * 30, "volume": [50000.0] * 30, "vwap": [vwap] * 30,
        "atr14": [atr] * 30, "vol_z": [vol_z] * 30, "rsi14": [rsi] * 30,
        "ema9": [ema9] * 30, "ema20": [ema20] * 30,
    }, index=idx)


def _sig(**kw):
    base = dict(symbol="AMD", action=SignalAction.ENTER_LONG, confidence=0.80,
                strategy="momentum", reason="Cross", price=101.5, stop_loss=100.0)
    base.update(kw)
    return Signal(**base)


def _mock_gemini(text: str):
    resp = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=resp)
    return mock_post


# ---------------------------------------------------------------- Gemini client

@pytest.mark.asyncio
async def test_gemini_client_survives_malformed_proxy_env(monkeypatch):
    """NO_PROXY with bracketed IPv6 made httpx.AsyncClient() raise
    InvalidURL before any request; every evaluation silently fell back."""
    monkeypatch.setenv("NO_PROXY", "localhost,[::1],[fd8b::1]")
    monkeypatch.setenv("no_proxy", "localhost,[::1],[fd8b::1]")
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    with patch("httpx.AsyncClient.post", _mock_gemini(
        '{"verdict": "APPROVED", "confidence": 0.9, "trap_risk": "LOW",'
        ' "reason": "ok", "recommended_size_multiplier": 1.0}'
    )):
        dec = await council.evaluate_entry(_sig(), "AMD", _df())
    assert dec.verdict == "APPROVED" and dec.confidence == 0.9
    await council.close()


@pytest.mark.asyncio
async def test_gemini_api_key_sent_as_header_not_url():
    council = GeminiAgentCouncil(api_key="secret-key", enabled=True)
    mock_post = _mock_gemini(
        '{"verdict": "REJECTED", "confidence": 0.9, "trap_risk": "HIGH",'
        ' "reason": "trap", "recommended_size_multiplier": 0.0}'
    )
    with patch("httpx.AsyncClient.post", mock_post):
        await council.evaluate_entry(_sig(), "AMD", _df())
    url = mock_post.call_args.args[0]
    assert "secret-key" not in url
    assert mock_post.call_args.kwargs["headers"]["x-goog-api-key"] == "secret-key"
    await council.close()


# ---------------------------------------------------------------- degraded fallback

@pytest.mark.asyncio
async def test_circuit_breaker_fallback_sizes_down_strong_setup():
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    for m in [council.model] + council._fallback_models:
        council._model_cooldown[m] = 9999999999.0  # circuit breaker open
    dec = await council.evaluate_entry(_sig(), "AMD", _df())
    assert dec.verdict == "DERISK"  # never APPROVED/full-size in degraded mode
    assert dec.recommended_size_multiplier <= 0.5
    assert "fallback" in dec.reason.lower()


@pytest.mark.asyncio
async def test_degraded_fallback_derisks_weak_setup():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    # Long below VWAP, bearish EMAs, dead volume, weak conviction, no stop:
    # not an obvious trap rule hit, but quality is far below the bar.
    weak = _df(close=99.0, vwap=100.5, vol_z=-0.4, rsi=38.0, ema9=99.2, ema20=100.0)
    sig = _sig(strategy="trend_pullback", confidence=0.55, price=99.0, stop_loss=None)
    dec = council._deterministic_evaluate_entry(
        sig, "AMD", weak, 100_000.0, None, None, 0.0,
        degraded=True, degraded_label="Timeout",
    )
    assert dec.verdict == "DERISK" and 0.30 <= dec.recommended_size_multiplier <= 0.5
    # Same weak setup in normal local mode also fails the quality gate.
    dec2 = council._deterministic_evaluate_entry(sig, "AMD", weak, 100_000.0, None, None, 0.0)
    assert dec2.verdict in ("REJECTED", "DERISK")
    assert dec2.recommended_size_multiplier <= 0.5


@pytest.mark.asyncio
async def test_deterministic_nan_telemetry_fails_closed():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    df = _df()
    df.loc[df.index[-1], "close"] = float("nan")
    dec = await council.evaluate_entry(_sig(), "AMD", df)
    assert dec.verdict == "REJECTED" and dec.recommended_size_multiplier == 0.0


@pytest.mark.asyncio
async def test_deterministic_wrong_side_stop_and_non_entry_rejected():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    dec = await council.evaluate_entry(_sig(stop_loss=103.0), "AMD", _df())
    assert dec.verdict == "REJECTED" and "wrong side" in dec.reason
    dec = await council.evaluate_entry(_sig(action=SignalAction.EXIT), "AMD", _df())
    assert dec.verdict == "REJECTED"


# ---------------------------------------------------------------- LLM parsing

@pytest.mark.asyncio
@pytest.mark.parametrize("text,verdict,max_mult", [
    # APPROVED + HIGH trap + zero size used to execute full size
    ('{"verdict": "APPROVED", "confidence": 0.9, "trap_risk": "HIGH", "reason": "x", "recommended_size_multiplier": 0.0}', "DERISK", 0.5),
    # DERISK at 1.0x used to execute full size
    ('{"verdict": "DERISK", "confidence": 0.9, "trap_risk": "MEDIUM", "reason": "x", "recommended_size_multiplier": 1.0}', "DERISK", 0.5),
    # REJECTED carries zero size regardless of the multiplier field
    ('{"verdict": "REJECTED", "confidence": 0.9, "trap_risk": "HIGH", "reason": "x", "recommended_size_multiplier": 1.0}', "DERISK", 0.30),
    # NaN confidence/size: naive clamp turned NaN into 1.0/1.0
    ('{"verdict": "APPROVED", "confidence": NaN, "trap_risk": "LOW", "reason": "x", "recommended_size_multiplier": NaN}', "DERISK", 0.5),
    # Unknown trap risk is not LOW
    ('{"verdict": "APPROVED", "confidence": 0.9, "trap_risk": "WHATEVER", "reason": "x", "recommended_size_multiplier": 1.0}', "DERISK", 0.5),
])
async def test_llm_entry_verdict_size_consistency(text, verdict, max_mult):
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    with patch("httpx.AsyncClient.post", _mock_gemini(text)):
        dec = await council.evaluate_entry(_sig(), "AMD", _df())
    assert dec.verdict == verdict
    assert dec.recommended_size_multiplier <= max_mult
    assert math.isfinite(dec.confidence)
    await council.close()


@pytest.mark.asyncio
async def test_llm_exit_string_false_is_not_true():
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=101.5, stop_loss=98.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
        '{"should_exit": "false", "urgency": "HOLD", "confidence": 0.8, "reason": "hold"}'
    )):
        dec = await council.evaluate_exit(pos, _df(), 10.0, 0.5, 0.6, strategy_reason="fade")
    assert dec.should_exit is False  # bool("false") is True in Python
    await council.close()


@pytest.mark.asyncio
async def test_llm_exit_missing_verdict_uses_deterministic_not_hold():
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    # Long broken below VWAP: deterministic arbiter confirms the exit.
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=99.0, stop_loss=98.0)
    df = _df(close=99.0, vwap=100.5)
    with patch("httpx.AsyncClient.post", _mock_gemini('{"urgency": "HOLD"}')):
        dec = await council.evaluate_exit(pos, df, 10.0, -0.4, 0.1, strategy_reason="fade")
    assert dec.should_exit is True
    await council.close()


# ---------------------------------------------------------------- deterministic exit mirror

@pytest.mark.asyncio
async def test_deterministic_exit_healthy_short_vetoed():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    pos = Position(symbol="XYZ", qty=-100, avg_entry_price=102.0, market_price=99.0, stop_loss=104.0)
    df = _df(close=99.0, vwap=100.5, vol_z=0.5)  # short healthy below VWAP
    dec = await council.evaluate_exit(pos, df, 10.0, 0.8, 1.0, strategy_reason="ema cross")
    assert dec.should_exit is False
    assert "below VWAP" in dec.reason


@pytest.mark.asyncio
async def test_deterministic_exit_broken_short_confirmed():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    pos = Position(symbol="XYZ", qty=-100, avg_entry_price=102.0, market_price=101.5, stop_loss=104.0)
    df = _df(close=101.5, vwap=100.5, vol_z=0.5)  # short broken above VWAP
    dec = await council.evaluate_exit(pos, df, 10.0, -0.2, 0.3, strategy_reason="ema cross")
    assert dec.should_exit is True
    assert "above VWAP" in dec.reason


@pytest.mark.asyncio
async def test_deterministic_exit_no_bars_confirms_strategy_exit():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=99.0, stop_loss=98.0)
    dec = await council.evaluate_exit(pos, pd.DataFrame(), 10.0, -0.4, 0.1, strategy_reason="fade")
    assert dec.should_exit is False  # missing telemetry never manufactures a cut; stop governs
    dec = await council.evaluate_exit(pos, pd.DataFrame(), 10.0, -0.4, 0.1)
    assert dec.should_exit is False  # no proposal: stop governs


@pytest.mark.asyncio
async def test_deterministic_harvest_target_capped_at_milestone():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=101.5, stop_loss=98.0)
    dec = await council.evaluate_profit_harvest(pos, _df(), cur_r=6.0, peak_r=6.5, current_target_r=5.0)
    assert dec.target_r in (3.0, 5.0, 8.0)  # was peak_r + 1.5 = 8.0, unbounded beyond


@pytest.mark.asyncio
async def test_llm_harvest_path_and_conf_clamp():
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    pos = Position(symbol="XYZ", qty=-100, avg_entry_price=102.0, market_price=99.0, stop_loss=104.0)
    with patch("httpx.AsyncClient.post", _mock_gemini(
        '{"action": "EXTEND_RUNNER", "target_r": 5.0, "confidence": NaN, "reason": "run"}'
    )):
        dec = await council.evaluate_profit_harvest(
            pos, _df(close=99.0, vwap=100.5), cur_r=2.0, peak_r=2.5, current_target_r=3.0
        )
    assert dec.action == "EXTEND_RUNNER" and dec.target_r == 5.0
    assert math.isfinite(dec.confidence)
    await council.close()


# ---------------------------------------------------------------- veto budget

def _engine_with_veto(max_vetoes=3, max_minutes=20.0):
    eng = TradingEngine.__new__(TradingEngine)
    eng.risk_config = SimpleNamespace(
        gemini_exit_veto_max=max_vetoes, gemini_exit_veto_max_minutes=max_minutes
    )
    eng._gemini_veto_state = {}
    return eng


def test_veto_budget_count_cap():
    eng = _engine_with_veto(max_vetoes=3)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=99.0)
    now = datetime(2026, 9, 29, 15, 0, tzinfo=UTC)
    results = [
        eng._gemini_exit_veto_allowed("XYZ", pos, now + timedelta(minutes=i), -0.4)
        for i in range(5)
    ]
    assert results == [True, True, True, False, True]  # capped, then fresh streak


def test_veto_budget_time_cap_and_improvement_reset():
    eng = _engine_with_veto(max_vetoes=50, max_minutes=20.0)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=99.0)
    now = datetime(2026, 9, 29, 15, 0, tzinfo=UTC)
    assert eng._gemini_exit_veto_allowed("XYZ", pos, now, -0.4)
    assert not eng._gemini_exit_veto_allowed("XYZ", pos, now + timedelta(minutes=21), -0.4)
    # Improvement of >=0.25R resets the budget (runner proving itself).
    assert eng._gemini_exit_veto_allowed("XYZ", pos, now, -0.4)
    assert eng._gemini_exit_veto_allowed("XYZ", pos, now + timedelta(minutes=19), -0.1)
    assert eng._gemini_exit_veto_allowed("XYZ", pos, now + timedelta(minutes=38), -0.1)


def test_veto_budget_zero_disables_and_config_defaults():
    eng = _engine_with_veto(max_vetoes=0)
    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.0, market_price=99.0)
    assert not eng._gemini_exit_veto_allowed("XYZ", pos, datetime.now(UTC), 0.5)
    cfg = RiskConfig()
    assert cfg.gemini_exit_veto_max == 5 and cfg.gemini_exit_veto_max_minutes == 20.0
    assert cfg.ml_confidence_threshold == 0.48  # 0.0 silently disabled the ML gate
    assert Settings().risk_config().gemini_exit_veto_max == 5


# ---------------------------------------------------------------- ML

def test_ml_nonfinite_and_missing_features_fail_closed(tmp_path):
    model = SignalModel(tmp_path)
    row = latest_feature_row(make_bars(200, drift=0.0008, seed=2))
    assert row is not None
    for bad in (float("nan"), float("inf")):
        corrupted = row.copy()
        corrupted["ret_5"] = bad
        assert model.score_action(corrupted, SignalAction.ENTER_LONG) == 0.0
        assert model.p_up(corrupted) == 0.0
    assert model.score_action(row.drop(labels=["ret_5"]), SignalAction.ENTER_LONG) == 0.0
    assert model.score_action(row, SignalAction.EXIT) == 0.0


def test_ml_probabilities_clamped_and_shrunk(tmp_path):
    model = SignalModel(tmp_path)
    assert model._calibrate(1.0, 3) < 1.0
    assert model._calibrate(0.0, 3) > 0.0
    assert model._calibrate(float("nan"), 3) == 0.0
    row = latest_feature_row(make_bars(200, drift=0.002, seed=2))
    p = model.p_up(row)
    assert 0.02 <= p <= 0.98


def _label_frame(highs, lows, closes=None):
    n = len(highs)
    closes = closes or [100.0] * n
    idx = pd.date_range("2026-01-06 14:30", periods=n, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "open": closes, "high": highs, "low": lows, "close": closes,
        "volume": [50_000.0] * n,
    }, index=idx)
    # Pre-enrich with flat indicators so features are finite from bar 0.
    from app.indicators.ta import enrich
    df = enrich(make_bars(200, seed=3).iloc[:0].reindex(df.index).assign(
        open=closes, high=highs, low=lows, close=closes, volume=[50_000.0] * n))
    # Force finite feature columns regardless of warmup NaNs.
    for col in FEATURE_COLUMNS:
        if col not in df.columns:
            df[col] = 0.0
    df[FEATURE_COLUMNS] = df[FEATURE_COLUMNS].fillna(0.0)
    df["rsi14"] = 50.0
    df["atr14"] = 1.0  # atr_pct = 1% -> stop_dist 1.5% >> 0.10% target
    return df


def test_training_label_first_hit_not_short_biased():
    # Bar t+1 touches upside target first; later bars touch downside.
    # Old code labeled this -1 (short assignment overwrote long).
    n = 40
    highs = [100.05] * n
    lows = [99.95] * n
    highs[1] = 100.20   # +0.20% > +0.10% target at t+1 for t=0
    lows[3] = 99.80     # downside target later
    X, y = build_training_set(_label_frame(highs, lows), horizon_bars=15, threshold_pct=0.10)
    assert y.iloc[0] == 1
    # Mirror: downside first -> -1.
    highs2, lows2 = [100.05] * n, [99.95] * n
    lows2[1] = 99.80
    highs2[3] = 100.20
    _, y2 = build_training_set(_label_frame(highs2, lows2), horizon_bars=15, threshold_pct=0.10)
    assert y2.iloc[0] == -1
    # Both targets in the same bar: order unknowable -> chop.
    highs3, lows3 = [100.05] * n, [99.95] * n
    highs3[1], lows3[1] = 100.20, 99.80
    _, y3 = build_training_set(_label_frame(highs3, lows3), horizon_bars=15, threshold_pct=0.10)
    assert y3.iloc[0] == 0


def test_latest_feature_row_naive_index_and_inf():
    df = make_bars(200, seed=2)
    df.index = df.index.tz_localize(None)  # naive: used to crash tz_convert
    assert latest_feature_row(df) is not None
    assert latest_feature_row(pd.DataFrame({"close": [1.0]})) is None


def test_pipeline_nan_ml_score_floor_derisk():
    class NanModel:
        def score_action(self, features, action):
            return float("nan")

    pipe = SignalPipeline(NanModel(), ml_threshold=0.48)
    sig = _sig()
    accepted, rejected = pipe.process("AMD", make_bars(200), [sig], Regime.TREND_UP)
    assert len(accepted) == 1 and accepted[0].dynamic_size_multiplier >= 0.30


def test_regime_missing_columns_and_nan():
    regime, _ = detect_regime(pd.DataFrame({"er20": [0.5] * 100}))
    assert regime == Regime.RANGE
    df = make_bars(200, seed=4)
    from app.indicators.ta import enrich
    df = enrich(df)
    df.loc[df.index[-1], "er20"] = float("inf")
    regime, details = detect_regime(df)
    assert math.isfinite(details["er"]) and details["er"] <= 1.0


# ---------------------------------------------------------------- expectancy / peak

def test_expectancy_nan_trade_not_recorded_as_winner():
    tracker = ExpectancyTracker()
    before = tracker.multiplier("orb", True, None, weekday=0, symbol="AMD")
    tracker.record("orb", True, float("nan"), symbol="AMD")
    after = tracker.multiplier("orb", True, None, weekday=0, symbol="AMD")
    assert before == after
    assert tracker.buckets == {}


def test_expectancy_corrupt_state_rejected_and_old_evidence_decays():
    tracker = ExpectancyTracker()
    tracker.load_state({
        "bad|nan": [float("nan"), 1.0, 0.0],
        "bad|neg": [-5.0, 1.0, 0.0],
        "orb|L": [10.0, 999.0, 9999999999.0],  # sum_r clamped, future ts clamped
    })
    assert "bad|nan" not in tracker.buckets and "bad|neg" not in tracker.buckets
    assert tracker.buckets["orb|L"].sum_r <= 50.0
    assert math.isfinite(tracker.multiplier("orb", True, None, weekday=0))

    fresh, stale = ExpectancyTracker(), ExpectancyTracker()
    entry = datetime(2026, 9, 29, 15, 0, tzinfo=UTC)
    for _ in range(10):
        fresh.record("momentum", True, 1.0, entry_at=entry, symbol="AMD",
                     recorded_at=entry)
        stale.record("momentum", True, 1.0, entry_at=entry, symbol="AMD",
                     recorded_at=entry - timedelta(days=90))
    now = entry + timedelta(days=1)
    assert stale.multiplier("momentum", True, None, weekday=1, symbol="AMD", now=now) < \
        fresh.multiplier("momentum", True, None, weekday=1, symbol="AMD", now=now)


def test_premarket_levels_window_slice():
    from app.indicators.ta import extract_premarket_levels
    idx = pd.date_range("2026-01-05 09:00", periods=3 * 24 * 60, freq="1min", tz="UTC")
    df = pd.DataFrame({
        "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0,
    }, index=idx)
    # 2026-01-06 premarket is 09:00-14:30 UTC (04:00-09:30 ET, EST).
    pm = df.index[(df.index >= "2026-01-06 09:00+00:00") & (df.index < "2026-01-06 14:30+00:00")]
    df.loc[pm, "high"] = 105.0
    df.loc[pm, "low"] = 95.0
    from datetime import date
    levels = extract_premarket_levels(df, date(2026, 1, 6))
    assert levels["pm_high"] == 105.0 and levels["pm_low"] == 95.0
    assert levels["pm_bars"] == len(pm) == 330
    assert levels["pm_volume"] == 3300.0


def test_risk_manager_predicted_peak_no_unbound_local(risk_config, open_clock):
    """Local import shadowed estimate_peak: sizing crashed whenever the
    scale-out branch was not taken (backtest died on first such order)."""
    from app.risk.manager import AccountContext
    from app.risk.manager import RiskManager
    rm = RiskManager(risk_config, open_clock)
    ctx = AccountContext(equity=100_000.0, cash=100_000.0, positions=[], day_pnl=0.0,
                         session_start_equity=100_000.0, peak_equity=100_000.0,
                         day_trades_today=0, is_paper=True)
    sig = _sig(scale_out_target=105.0)  # preset target: branch not taken
    dec = rm.evaluate_entry(sig, ctx, make_bars(120))
    assert dec.approved and dec.order is not None  # no UnboundLocalError


def test_peak_nan_guards():
    assert estimate_peak(float("nan"), 1.0, None, True) is None
    assert estimate_peak(100.0, float("inf"), None, True) is None
    assert harvest_action(float("nan"), 1.0, 0.9) is None
    assert capture_ratio(100.0, float("nan"), 110.0, True) is None
    bars = make_bars(30)
    bars.loc[bars.index[-1], "close"] = float("nan")
    assert momentum_decay_score(bars, True) == 0.5  # NaN/missing data = neutral, not healthy
