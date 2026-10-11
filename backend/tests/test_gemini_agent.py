"""Unit tests for Gemini AI Agent Council.

Validates:
1. Graceful offline fallback when no API key is present.
2. Structured parsing of APPROVED, REJECTED, and DERISK verdicts.
3. Timeout safety and fail-safe approval.
4. Active position exit thesis evaluation.
5. TradingEngine integration: gating trapped signals and scaling de-risked signals.
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil, GeminiDecision, GeminiExitDecision
from app.core.domain import Order, OrderRequest, OrderSide, OrderType, Position, Regime, Signal, SignalAction


@pytest.fixture
def sample_df():
    now = datetime(2026, 9, 29, 10, 0, tzinfo=UTC)
    times = [now + timedelta(minutes=i) for i in range(30)]
    return pd.DataFrame({
        "open": [100.0] * 30,
        "high": [102.0] * 30,
        "low": [99.5] * 30,
        "close": [101.5] * 30,
        "volume": [50000.0] * 30,
        "vwap": [100.5] * 30,
        "atr14": [1.0] * 30,
        "vol_z": [2.1] * 30,
        "rsi14": [62.0] * 30,
        "ema9": [101.2] * 30,
        "ema20": [100.8] * 30,
    }, index=times)


@pytest.mark.asyncio
async def test_gemini_inactive_fails_closed(sample_df):
    """When disabled, Gemini cannot be replaced by a deterministic approval."""
    council = GeminiAgentCouncil(api_key="", enabled=False)
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8, strategy="momentum", reason="Breakout", price=101.5)

    decision = await council.evaluate_entry(sig, "AAPL", sample_df)
    assert decision.verdict == "REJECTED"
    assert decision.recommended_size_multiplier == 0.0
    assert "disabled" in decision.reason.lower()


@pytest.mark.asyncio
async def test_gemini_entry_approval(sample_df):
    """Verifies clean parsing of Gemini approval verdict."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    sig = Signal(symbol="NVDA", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="gap_and_go", reason="Gap continuation", price=101.5)

    mock_gemini_response = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": '{"verdict": "APPROVED", "confidence": 0.92, "trap_risk": "LOW", "reason": "Surging institutional volume and clean VWAP structure.", "recommended_size_multiplier": 1.0}'
                }]
            }
        }]
    }

    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=mock_gemini_response)

    with patch("httpx.AsyncClient.post", mock_post):
        decision = await council.evaluate_entry(sig, "NVDA", sample_df)
        assert decision.verdict == "APPROVED"
        assert decision.confidence == 0.92
        assert decision.trap_risk == "LOW"
        assert decision.recommended_size_multiplier == 1.0
    await council.close()


@pytest.mark.asyncio
async def test_gemini_entry_rejection_trap(sample_df):
    """Verifies that an exhaustion climax trap is rejected by Gemini."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    sig = Signal(symbol="PUMP", action=SignalAction.ENTER_LONG, confidence=0.70, strategy="momentum", reason="Climax buy", price=101.5)

    mock_gemini_response = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": '{"verdict": "REJECTED", "confidence": 0.88, "trap_risk": "HIGH", "reason": "Parabolic overextension into heavy overhead resistance.", "recommended_size_multiplier": 0.0}'
                }]
            }
        }]
    }

    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=mock_gemini_response)

    with patch("httpx.AsyncClient.post", mock_post):
        decision = await council.evaluate_entry(sig, "PUMP", sample_df)
        assert decision.verdict == "REJECTED"
        assert decision.trap_risk == "HIGH"
        assert decision.recommended_size_multiplier == 0.0
        assert "Parabolic" in decision.reason
    await council.close()


@pytest.mark.asyncio
async def test_gemini_entry_derisk(sample_df):
    """Verifies de-risking multiplier parsing."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    sig = Signal(symbol="TSLA", action=SignalAction.ENTER_LONG, confidence=0.75, strategy="bb_squeeze", reason="Squeeze break", price=101.5)

    mock_gemini_response = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": '{"verdict": "DERISK", "confidence": 0.70, "trap_risk": "MEDIUM", "reason": "Valid pattern but elevated market divergence.", "recommended_size_multiplier": 0.5}'
                }]
            }
        }]
    }

    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=mock_gemini_response)

    with patch("httpx.AsyncClient.post", mock_post):
        decision = await council.evaluate_entry(sig, "TSLA", sample_df)
        assert decision.verdict == "DERISK"
        assert decision.recommended_size_multiplier == 0.5
    await council.close()


@pytest.mark.asyncio
async def test_gemini_timeout_fails_closed(sample_df):
    """Network timeout must not allow a trade without Gemini approval."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True, timeout_sec=0.01)
    sig = Signal(symbol="AMD", action=SignalAction.ENTER_LONG, confidence=0.80, strategy="momentum", reason="Cross", price=101.5)

    async def slow_post(*args, **kwargs):
        await asyncio.sleep(0.05)
        raise asyncio.TimeoutError()

    with patch("httpx.AsyncClient.post", slow_post):
        decision = await council.evaluate_entry(sig, "AMD", sample_df)
        assert decision.verdict == "REJECTED"
        assert "timeout" in decision.reason.lower()
    await council.close()


@pytest.mark.asyncio
async def test_gemini_exit_evaluation(sample_df):
    """Verifies active position exit advisory."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    pos = Position(
        symbol="XYZ",
        qty=100,
        avg_entry_price=100.0,
        market_price=100.10,
        stop_loss=98.0,
    )

    mock_gemini_response = {
        "candidates": [{
            "content": {
                "parts": [{
                    "text": '{"should_exit": true, "urgency": "SCRATCH_EARLY", "confidence": 0.85, "reason": "Volume has completely died and price is stalling below VWAP."}'
                }]
            }
        }]
    }

    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=mock_gemini_response)

    with patch("httpx.AsyncClient.post", mock_post):
        exit_dec = await council.evaluate_exit(pos, sample_df, age_minutes=8.0, cur_r=0.05, peak_r=0.10)
        assert exit_dec.should_exit is True
        assert exit_dec.urgency == "SCRATCH_EARLY"
        assert "stalling" in exit_dec.reason.lower()
    await council.close()


@pytest.mark.asyncio
async def test_engine_gates_trade_when_gemini_rejects(sample_df):
    """Verifies that TradingEngine._handle_entries blocks trade execution when Gemini rejects."""
    from types import SimpleNamespace
    from app.core.engine import TradingEngine
    from app.core.domain import utcnow

    eng = object.__new__(TradingEngine)
    eng._session_ticker_losses = {}
    eng.insights = MagicMock()
    eng.insights.on_signal = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.insights.on_gemini_decision = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng.clock = MagicMock(session_date=lambda now: "2026-09-29")
    eng._note_entry_results = MagicMock()
    eng._build_entry_ctx = AsyncMock(return_value=SimpleNamespace(equity=100000.0, cash=100000.0, open_positions=[], open_risk=0.0, daily_realized_pnl=0.0, peak_equity=100000.0))
    eng.recent_orders = MagicMock()
    eng.db = MagicMock()

    # Pipeline accepts the raw signal
    sig = Signal(symbol="TRAP", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="momentum", reason="Cross", price=101.5)
    eng.pipeline = MagicMock()
    eng.pipeline.process = MagicMock(return_value=([sig], []))

    # Risk manager approves order
    mock_order = OrderRequest(symbol="TRAP", side=OrderSide.BUY, qty=100, order_type=OrderType.MARKET, strategy="momentum")
    eng.risk = MagicMock()
    eng.risk.evaluate_entry = MagicMock(return_value=SimpleNamespace(approved=True, order=mock_order, reason="Risk OK"))

    # Broker mock
    eng.broker = MagicMock()
    eng.broker.submit = AsyncMock(return_value=None)

    # Gemini Council rejects the trap!
    mock_council = MagicMock()
    mock_council.enabled = True
    mock_council.evaluate_entry = AsyncMock(
        return_value=GeminiDecision(verdict="REJECTED", confidence=0.90, trap_risk="HIGH", reason="Parabolic trap", recommended_size_multiplier=0.0)
    )
    eng.gemini_council = mock_council

    await eng._handle_entries("TRAP", [sig], sample_df, Regime.TREND_UP, utcnow())

    # Broker submit must NEVER be called because Gemini gate blocked it!
    eng.broker.submit.assert_not_called()
    eng.insights.on_gemini_decision.assert_called_once_with(
        symbol="TRAP", verdict="REJECTED", reason="Parabolic trap", trap_risk="HIGH"
    )


@pytest.mark.asyncio
async def test_missing_key_fails_closed_for_bear_trap_candidate(sample_df):
    """Without the Gemini API, no local heuristic may approve an entry."""
    council = GeminiAgentCouncil(api_key="", enabled=True)
    # sample_df has close=101.5, vwap=100.5, ema9=101.2, ema20=100.8 (bullish structure)
    short_sig = Signal(symbol="HOOD", action=SignalAction.ENTER_SHORT, confidence=0.8, strategy="rsi2_reversion", reason="Overbought", price=101.5)

    decision = await council.evaluate_entry(short_sig, "HOOD", sample_df)
    assert decision.verdict == "REJECTED"
    assert decision.trap_risk == "HIGH"
    assert decision.recommended_size_multiplier == 0.0
    assert "api key unavailable" in decision.reason.lower()


@pytest.mark.asyncio
async def test_missing_key_fails_closed_for_parabolic_candidate(sample_df):
    """Without Gemini, candidates fail closed instead of local scoring."""
    council = GeminiAgentCouncil(api_key="", enabled=True)
    blown_df = sample_df.copy()
    blown_df["close"] = 105.0  # 4.5 ATR above VWAP (100.5)
    blown_df["rsi14"] = 84.0

    long_sig = Signal(symbol="RUNNER", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="momentum", reason="High breakout", price=105.0)

    decision = await council.evaluate_entry(long_sig, "RUNNER", blown_df)
    assert decision.verdict == "REJECTED"
    assert decision.trap_risk == "HIGH"
    assert decision.recommended_size_multiplier == 0.0
    assert "api key unavailable" in decision.reason.lower()


@pytest.mark.asyncio
async def test_missing_key_holds_position_for_gemini_exit(sample_df):
    """When Gemini is unavailable, local heuristics must not issue discretionary exits."""
    council = GeminiAgentCouncil(api_key="", enabled=True)
    stalled_df = sample_df.copy()
    stalled_df["close"] = 99.8  # Lost VWAP (100.5)
    stalled_df["vol_z"] = -1.2  # Volume collapsed

    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.2, market_price=99.8, stop_loss=98.0)
    exit_dec = await council.evaluate_exit(pos, stalled_df, age_minutes=12.0, cur_r=-0.15, peak_r=0.08)

    assert exit_dec.should_exit is False
    assert exit_dec.urgency == "HOLD"
    assert "api key unavailable" in exit_dec.reason.lower()


@pytest.mark.asyncio
async def test_engine_order_attribution_on_gemini_approval(sample_df):
    """Verifies that TradingEngine attributes Gemini verdict and confidence to order."""
    from types import SimpleNamespace
    from app.core.domain import Order, utcnow
    from app.core.engine import TradingEngine

    eng = TradingEngine.__new__(TradingEngine)
    eng.mode = "demo"
    eng._tick_count = 1
    eng.recent_orders = deque()
    eng.insights = MagicMock()
    eng.insights.on_gemini_decision = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.insights.on_signal = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng._note_entry_results = MagicMock()
    eng._scaled_out_symbols = set()
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="momentum", price=100.0)
    eng.pipeline = MagicMock()
    eng.pipeline.process = MagicMock(return_value=([sig], []))
    eng.clock = MagicMock()
    eng.clock.session_date = MagicMock(return_value="2026-09-30")
    eng._session_ticker_losses = {}
    eng._mover_meta = {}
    eng._build_entry_ctx = AsyncMock(return_value=SimpleNamespace(equity=100_000.0))
    eng.db = MagicMock()

    mock_order = OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=100, order_type=OrderType.MARKET, strategy="momentum")
    eng.risk = MagicMock()
    eng.risk.evaluate_entry = MagicMock(return_value=SimpleNamespace(approved=True, order=mock_order, reason="Risk OK"))

    submitted_order = Order(
        client_order_id="123",
        symbol="AAPL",
        side=OrderSide.BUY,
        qty=100,
        order_type=OrderType.MARKET,
        strategy="momentum",
        reason="Risk OK",
    )
    eng.broker = MagicMock()
    eng.broker.submit = AsyncMock(return_value=submitted_order)

    mock_council = MagicMock()
    mock_council.enabled = True
    mock_council.evaluate_entry = AsyncMock(
        return_value=GeminiDecision(verdict="APPROVED", confidence=0.92, trap_risk="LOW", reason="Institutional conviction", recommended_size_multiplier=1.0)
    )
    eng.gemini_council = mock_council

    await eng._handle_entries("AAPL", [sig], sample_df, Regime.TREND_UP, utcnow())

    assert mock_order.ai_verdict == "APPROVED"
    assert mock_order.ai_confidence == 0.92
    assert "Institutional conviction" in mock_order.ai_reason
    assert "[APPROVED]" in mock_order.reason
    eng.broker.submit.assert_called_once_with(mock_order)




@pytest.mark.asyncio
async def test_gemini_runner_extension_milestones(sample_df):
    """Gemini can extend a runner only to supported +3R/+5R/+8R milestones."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    pos = Position(symbol="RUN", qty=100, avg_entry_price=100.0, market_price=105.0, stop_loss=98.0)
    response = {"candidates": [{"content": {"parts": [{"text": '{"should_exit": false, "urgency": "EXTEND_RUNNER", "target_r": 5.0, "confidence": 0.91, "reason": "Strong structure and accelerating relative volume."}'}]}}]}
    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=response)
    with patch("httpx.AsyncClient.post", mock_post):
        decision = await council.evaluate_exit(pos, sample_df, age_minutes=12.0, cur_r=2.5, peak_r=2.8)
    assert decision.urgency == "EXTEND_RUNNER"
    assert decision.should_exit is False
    assert decision.target_r == 5.0
    await council.close()


@pytest.mark.asyncio
async def test_invalid_runner_milestone_fails_to_hold(sample_df):
    """An unrecognized Gemini target must not change or close the position."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    pos = Position(symbol="RUN", qty=100, avg_entry_price=100.0, market_price=105.0, stop_loss=98.0)
    response = {"candidates": [{"content": {"parts": [{"text": '{"should_exit": false, "urgency": "EXTEND_RUNNER", "target_r": 4.0, "confidence": 0.91, "reason": "test"}'}]}}]}
    mock_post = AsyncMock()
    mock_post.return_value.status_code = 200
    mock_post.return_value.json = MagicMock(return_value=response)
    with patch("httpx.AsyncClient.post", mock_post):
        decision = await council.evaluate_exit(pos, sample_df, age_minutes=12.0, cur_r=2.5, peak_r=2.8)
    assert decision.urgency == "HOLD"
    assert decision.should_exit is False
    assert decision.target_r is None
    await council.close()
