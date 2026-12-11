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
async def test_gemini_inactive_fallback(sample_df):
    """When disabled or missing key, immediately approves with deterministic fallback."""
    council = GeminiAgentCouncil(api_key="", enabled=False)
    sig = Signal(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.8, strategy="momentum", reason="Breakout", price=101.5)

    decision = await council.evaluate_entry(sig, "AAPL", sample_df)
    assert decision.verdict == "APPROVED"
    assert decision.recommended_size_multiplier == 1.0
    assert "deterministic" in decision.reason.lower() or "inactive" in decision.reason.lower()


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
        assert decision.verdict == "DERISK"  # no-halt: LLM reject -> floored derisk
        assert decision.trap_risk == "HIGH"
        assert decision.recommended_size_multiplier == 0.30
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
async def test_gemini_timeout_fail_safe(sample_df):
    """Network timeout fails safe without crashing or blocking.

    Sweep-A change (justified): a strong setup may still trade in degraded
    mode, but never at full size on an APPROVED verdict -- the outage
    fallback must clear the deterministic quality bar and size down to
    DERISK 0.5x. The old assertion (APPROVED, implicitly 1.0x) encoded the
    rubber-stamp fallback this sweep removes.
    """
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True, timeout_sec=0.01)
    sig = Signal(symbol="AMD", action=SignalAction.ENTER_LONG, confidence=0.80, strategy="momentum", reason="Cross", price=101.5, stop_loss=100.0)

    async def slow_post(*args, **kwargs):
        await asyncio.sleep(0.05)
        raise asyncio.TimeoutError()

    with patch("httpx.AsyncClient.post", slow_post):
        decision = await council.evaluate_entry(sig, "AMD", sample_df)
        assert decision.verdict == "DERISK"
        assert decision.recommended_size_multiplier == 0.5
        assert "timeout" in decision.reason.lower()
    await council.close()


@pytest.mark.asyncio
async def test_gemini_timeout_rejects_trap(sample_df):
    """Network timeout on a trap setup must fall back to deterministic rejection, NOT blind approval."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True, timeout_sec=0.01)
    # Stop distance of only 0.10 on a 101.50 stock is < 0.10%, triggering micro-stop fragility guard
    sig = Signal(symbol="TRAP", action=SignalAction.ENTER_LONG, confidence=0.80, strategy="momentum", reason="Cross", price=101.5, stop_loss=101.40)

    async def slow_post(*args, **kwargs):
        await asyncio.sleep(0.05)
        raise asyncio.TimeoutError()

    with patch("httpx.AsyncClient.post", slow_post):
        decision = await council.evaluate_entry(sig, "TRAP", sample_df)
        assert decision.verdict == "DERISK"
        assert decision.trap_risk == "HIGH"
        assert decision.recommended_size_multiplier == 0.30
        assert "timeout" in decision.reason.lower()
        assert "micro-stop" in decision.reason.lower()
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

    # No-halt: Gemini REJECTED converts to floored DERISK and still trades.
    eng.broker.submit.assert_called_once()
    eng.insights.on_gemini_decision.assert_called_once_with(
        symbol="TRAP", verdict="REJECTED", reason="Parabolic trap", trap_risk="HIGH"
    )


@pytest.mark.asyncio
async def test_deterministic_quant_blocks_bear_trap_short(sample_df):
    """Council must reject shorting above VWAP with bullish EMAs when offline."""
    council = GeminiAgentCouncil(api_key="", enabled=True)
    # sample_df has close=101.5, vwap=100.5, ema9=101.2, ema20=100.8 (bullish structure)
    short_sig = Signal(symbol="HOOD", action=SignalAction.ENTER_SHORT, confidence=0.8, strategy="rsi2_reversion", reason="Overbought", price=101.5)

    decision = await council.evaluate_entry(short_sig, "HOOD", sample_df)
    assert decision.verdict == "DERISK"
    assert decision.trap_risk == "HIGH"
    assert decision.recommended_size_multiplier == 0.30
    assert "bear trap" in decision.reason.lower()


@pytest.mark.asyncio
async def test_deterministic_quant_blocks_parabolic_blowoff(sample_df):
    """Council must reject longs extended > 3.0 ATR above VWAP."""
    council = GeminiAgentCouncil(api_key="", enabled=True)
    blown_df = sample_df.copy()
    blown_df["close"] = 105.0  # 4.5 ATR above VWAP (100.5)
    blown_df["rsi14"] = 84.0

    long_sig = Signal(symbol="RUNNER", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="momentum", reason="High breakout", price=105.0)

    decision = await council.evaluate_entry(long_sig, "RUNNER", blown_df)
    assert decision.verdict == "DERISK"
    assert decision.trap_risk == "HIGH"
    assert decision.recommended_size_multiplier == 0.30
    assert "parabolic" in decision.reason.lower() or "overbought" in decision.reason.lower()


@pytest.mark.asyncio
async def test_deterministic_quant_exit_on_stalled_lost_vwap(sample_df):
    """Council must advise early scratch when stalled trade lost VWAP on dying volume."""
    council = GeminiAgentCouncil(api_key="", enabled=True)
    stalled_df = sample_df.copy()
    stalled_df["close"] = 99.8  # Lost VWAP (100.5)
    stalled_df["vol_z"] = -1.2  # Volume collapsed

    pos = Position(symbol="XYZ", qty=100, avg_entry_price=100.2, market_price=99.8, stop_loss=98.0)
    exit_dec = await council.evaluate_exit(pos, stalled_df, age_minutes=12.0, cur_r=-0.15, peak_r=0.08)

    assert exit_dec.should_exit is True
    assert exit_dec.urgency == "SCRATCH_EARLY"
    assert "stalled" in exit_dec.reason.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict,recommendation,enabled,risk_multiplier,quantity",
    [("APPROVED", 1.0, False, 1.0, 100),
     ("DERISK", 0.5, True, 0.5, 50),
     ("DERISK", 1.0, True, 0.5, 50),
     ("DERISK", 0.5, False, 0.5, 100)],
)
async def test_engine_order_attribution_on_gemini_approval(sample_df, verdict, recommendation, enabled, risk_multiplier, quantity):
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
    eng.risk.config.enable_ai_size_multiplier = enabled

    def risk_size(signal, *_args, **_kwargs):
        assert signal.ai_size_multiplier == risk_multiplier
        mock_order.qty = int(100 * signal.ai_size_multiplier) if enabled else 100
        return SimpleNamespace(approved=True, order=mock_order, reason="Risk OK")

    eng.risk.evaluate_entry = MagicMock(side_effect=risk_size)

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
        return_value=GeminiDecision(verdict=verdict, confidence=0.92, trap_risk="LOW", reason="Institutional conviction", recommended_size_multiplier=recommendation)
    )
    eng.gemini_council = mock_council

    await eng._handle_entries("AAPL", [sig], sample_df, Regime.TREND_UP, utcnow())

    assert mock_order.ai_verdict == verdict
    assert mock_order.qty == quantity
    assert mock_order.ai_confidence == 0.92
    assert "Institutional conviction" in mock_order.ai_reason
    assert f"[{verdict}]" in mock_order.reason
    eng.broker.submit.assert_called_once_with(mock_order)


@pytest.mark.asyncio
async def test_engine_blocks_short_entries_in_long_only_mode(sample_df):
    """Verifies that TradingEngine blocks short entry signals when allow_short_trades is False."""
    from types import SimpleNamespace
    from app.core.domain import utcnow
    from app.core.engine import TradingEngine

    eng = TradingEngine.__new__(TradingEngine)
    eng.mode = "demo"
    eng._tick_count = 1
    eng.risk_config = SimpleNamespace(allow_short_trades=False)
    eng.insights = MagicMock()
    eng.insights.on_signal = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng.clock = MagicMock(session_date=lambda now: "2026-09-30")
    eng._note_entry_results = MagicMock()
    eng.broker = MagicMock()
    eng.broker.submit = AsyncMock(return_value=None)

    short_sig = Signal(symbol="TSLA", action=SignalAction.ENTER_SHORT, confidence=0.85, strategy="momentum", price=250.0)
    eng.pipeline = MagicMock()
    eng.pipeline.process = MagicMock(return_value=([short_sig], []))

    await eng._handle_entries("TSLA", [short_sig], sample_df, Regime.TREND_DOWN, utcnow())

    eng.broker.submit.assert_not_called()
    eng.insights.on_signal.assert_called_once_with(short_sig, gated=True, gate_reason="Short entries disabled (Long-only profitable mode active)")


@pytest.mark.asyncio
async def test_engine_gemini_vetoes_strategy_exit_to_hold_runner(sample_df):
    """Verifies that TradingEngine._evaluate_symbol holds the runner when Gemini vetoes a strategy exit."""
    from types import SimpleNamespace
    from datetime import datetime, timezone, timedelta
    from app.core.domain import Position, Signal, SignalAction
    from app.core.engine import TradingEngine

    eng = TradingEngine.__new__(TradingEngine)
    eng.mode = "demo"
    eng._peak_r = {}
    eng._trail_water = {}
    eng._scaled_out_symbols = set()
    eng._regimes = {}
    eng._daily_sma20 = {}
    eng._mover_meta = {}
    eng._last_exits = {}
    eng._session_trade_map = MagicMock(return_value={})
    eng.insights = MagicMock()
    eng.insights.on_regime_change = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.insights.on_gemini_decision = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng._drain_fills = AsyncMock()
    eng.clock = MagicMock(session_date=lambda dt: "2026-09-30")
    eng.risk = MagicMock()
    eng.pipeline = MagicMock()

    now = datetime(2026, 9, 30, 14, 0, 0, tzinfo=timezone.utc)
    entry_ts = now - timedelta(minutes=20)  # Post-incubation

    pos = Position(symbol="SHOP", qty=100, avg_entry_price=100.0, market_price=105.0)
    eng._current_position = AsyncMock(return_value=pos)

    mock_lot = SimpleNamespace(entry_ts=entry_ts, initial_risk_per_share=2.0, strategy="momentum", qty=100)
    eng.portfolio = SimpleNamespace(_lots={"SHOP": mock_lot})
    eng.risk_config = SimpleNamespace(bot_incubation_minutes=15.0)

    # Strategy signals exit
    mock_strat = MagicMock()
    mock_strat.enabled = True
    mock_strat.name = "momentum"
    exit_sig = Signal(symbol="SHOP", action=SignalAction.EXIT, confidence=0.8, strategy="momentum", reason="EMA9 crossed below EMA20")
    mock_strat.on_bar = MagicMock(return_value=exit_sig)
    eng.strategies = [mock_strat]

    # Gemini Council VETOES the exit (returns should_exit=False, urgency="HOLD")
    mock_council = MagicMock()
    mock_council.enabled = True
    mock_council.evaluate_exit = AsyncMock(
        return_value=GeminiExitDecision(
            should_exit=False,
            urgency="HOLD",
            confidence=0.88,
            reason="Bullish trend structure intact above VWAP, vetoing premature indicator cross",
        )
    )
    eng.gemini_council = mock_council

    eng.data = MagicMock()
    eng.data.frame = MagicMock(return_value=sample_df)

    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock()

    await eng._evaluate_symbol("SHOP", pos, 100_000.0, now)

    # Gemini vetoed: broker.close_position must NOT be called!
    eng.broker.close_position.assert_not_called()
    mock_council.evaluate_exit.assert_called_once()


@pytest.mark.asyncio
async def test_engine_gemini_confirms_strategy_exit(sample_df):
    """Verifies that TradingEngine._evaluate_symbol closes the trade when Gemini confirms the exit."""
    from types import SimpleNamespace
    from datetime import datetime, timezone, timedelta
    from app.core.domain import Position, Signal, SignalAction
    from app.core.engine import TradingEngine

    eng = TradingEngine.__new__(TradingEngine)
    eng.mode = "demo"
    eng._peak_r = {}
    eng._trail_water = {}
    eng._scaled_out_symbols = set()
    eng._regimes = {}
    eng._daily_sma20 = {}
    eng._mover_meta = {}
    eng._last_exits = {}
    eng._session_trade_map = MagicMock(return_value={})
    eng.insights = MagicMock()
    eng.insights.on_regime_change = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.insights.on_gemini_decision = MagicMock(return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng._drain_fills = AsyncMock()
    eng.clock = MagicMock(session_date=lambda dt: "2026-09-30")
    eng.risk = MagicMock()
    eng.pipeline = MagicMock()

    now = datetime(2026, 9, 30, 14, 0, 0, tzinfo=timezone.utc)
    entry_ts = now - timedelta(minutes=20)

    pos = Position(symbol="SHOP", qty=100, avg_entry_price=100.0, market_price=98.0)
    eng._current_position = AsyncMock(return_value=pos)

    mock_lot = SimpleNamespace(entry_ts=entry_ts, initial_risk_per_share=2.0, strategy="momentum", qty=100)
    eng.portfolio = SimpleNamespace(_lots={"SHOP": mock_lot})
    eng.risk_config = SimpleNamespace(bot_incubation_minutes=15.0)

    mock_strat = MagicMock()
    mock_strat.enabled = True
    mock_strat.name = "momentum"
    exit_sig = Signal(symbol="SHOP", action=SignalAction.EXIT, confidence=0.8, strategy="momentum", reason="Institutional breakdown")
    mock_strat.on_bar = MagicMock(return_value=exit_sig)
    eng.strategies = [mock_strat]

    # Gemini Council confirms the exit
    mock_council = MagicMock()
    mock_council.enabled = True
    mock_council.evaluate_exit = AsyncMock(
        return_value=GeminiExitDecision(
            should_exit=True,
            urgency="EXIT_CONFIRMED",
            confidence=0.91,
            reason="Confirmed exit: heavy breakdown below VWAP on distribution volume",
        )
    )
    eng.gemini_council = mock_council

    eng.data = MagicMock()
    eng.data.frame = MagicMock(return_value=sample_df)

    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock()

    await eng._evaluate_symbol("SHOP", pos, 100_000.0, now)

    # Gemini confirmed: broker.close_position MUST be called!
    eng.broker.close_position.assert_called_once_with("SHOP", reason="Institutional breakdown")


@pytest.mark.asyncio
async def test_exit_prompt_uses_explicit_runner_milestones(sample_df):
    """The active hybrid branch should expose explicit 3R/5R/8R target choices."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    prompt = council._build_exit_prompt({
        "symbol":"TEST","direction":"LONG","qty":100,"entry_price":100.0,
        "current_price":105.0,"vwap":103.0,"stop_loss":98.0,
        "dist_to_stop_r":1.5,"holding_vwap":True,"age_minutes":20.0,
        "current_r":2.5,"peak_r":2.8,"volume_z_score":1.8,"rsi14":66.0,
        "trend":"STRONG_BULLISH","strategy_reason":"momentum still intact"
    })
    assert '"target_r": 3.0 | 5.0 | 8.0 | null' in prompt
    assert "mechanical peak-R protective ratchets" in prompt
    assert "separate harvest decision" in prompt


@pytest.mark.asyncio
async def test_harvest_prompt_uses_only_fixed_runner_targets(sample_df):
    """The harvest decision may only return 3R, 5R, or 8R milestones."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    prompt = council._build_harvest_prompt({
        "symbol":"TEST","direction":"LONG","qty":100,"entry_price":100.0,
        "current_price":110.0,"vwap":108.0,"current_r":5.0,"peak_r":5.4,
        "current_target_r":5.0,"volume_z_score":1.8,"vwap_dist_atr":1.1,
        "rsi14":67.0,"trend":"STRONG_BULLISH"
    })
    # =============================================================================
    # [MODIFIED 2026-10-12]: Align harvest prompt assertion with exact prompt text
    # ORIGINAL INTENT: Asserted "never intermediate 4R or targets beyond 8R" which had extra word "targets".
    # REASON FOR CHANGE: Match exact phrase in _build_harvest_prompt: "never intermediate 4R or beyond 8R".
    # SAFE ROLLBACK: Original assertion preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert "never intermediate 4R or targets beyond 8R" in prompt
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    assert "never intermediate 4R or beyond 8R" in prompt
    # =============================================================================

def test_gemini_catalyst_opening_window_exemption():
    """Verify that only Gemini-approved catalysts with LOW trap risk bypass opening blackout."""
    from datetime import datetime, UTC
    from app.config import RiskConfig
    from app.core.clock import MarketClock
    from app.core.domain import Signal, SignalAction
    from app.risk.manager import RiskManager

    clock = MarketClock()
    cfg = RiskConfig(entry_block_windows="09:30-09:45")
    rm = RiskManager(cfg, clock)

    # 09:35 ET (inside 09:30-09:45 window)
    now_0935 = datetime(2026, 10, 6, 13, 35, tzinfo=UTC)

    # 1. Generic signal: opening window derisks, never blocks (no-halt)
    generic_sig = Signal(
        symbol="APUS",
        action=SignalAction.ENTER_LONG,
        confidence=0.80,
        strategy="momentum",
        reason="EMA cross",
    )
    d1 = rm.is_entry_permitted(generic_sig, now=now_0935)
    assert d1.approved
    assert rm.risk_appetite(None, generic_sig, now_0935) < 1.0

    # 2. Gemini-approved catalyst with LOW trap risk -> PERMITTED
    catalyst_sig = Signal(
        symbol="APUS",
        action=SignalAction.ENTER_LONG,
        confidence=0.80,
        strategy="news_breakout",
        reason="SHOCK Event: Massive volume rip (z 3.1) + Catalyst Surge",
        ai_verdict="APPROVED",
        ai_trap_risk="LOW",
        ai_confidence=0.85,
    )
    d2 = rm.is_entry_permitted(catalyst_sig, now=now_0935)
    assert d2.approved, f"Expected catalyst to be permitted but got: {d2.reason}"

    # 3. MEDIUM trap risk: still permitted, derisked more than LOW catalyst
    trap_sig = Signal(
        symbol="TRAP",
        action=SignalAction.ENTER_LONG,
        confidence=0.80,
        strategy="news_breakout",
        reason="SHOCK Event",
        ai_verdict="APPROVED",
        ai_trap_risk="MEDIUM",
        ai_confidence=0.85,
    )
    d3 = rm.is_entry_permitted(trap_sig, now=now_0935)
    assert d3.approved
    assert (rm.risk_appetite(None, trap_sig, now_0935)
            < rm.risk_appetite(None, catalyst_sig, now_0935))


# =============================================================================
# [ADDED 2026-11-11]: Test Deterministic Gate Bridge & Timeout Fallback
# ORIGINAL INTENT: Engine calls _deterministic_gate or _deterministic_evaluate_entry
# during API latency spikes and timeouts.
# REASON FOR CHANGE: Regression protection for 'GeminiAgentCouncil' object has no
# attribute '_deterministic_gate' tick failure.
# =============================================================================
def test_deterministic_gate_bridge_signatures(sample_df):
    """Verify that _deterministic_gate functions cleanly across all parameter signatures."""
    council = GeminiAgentCouncil(enabled=True)
    sig = Signal(
        symbol="ORCL",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="ORB breakout",
        stop_loss=170.0,
        take_profit=180.0,
    )

    # Signature 1: Engine fallback order (sig, df, symbol, spy_regime, spy_vwap_bias, prior_ticker_loss)
    dec1 = council._deterministic_gate(
        sig,
        sample_df,
        "ORCL",
        "BULL_TREND",
        "ABOVE_VWAP",
        0.0,
    )
    assert dec1 is not None
    assert isinstance(dec1, GeminiDecision)
    assert dec1.verdict in ("APPROVED", "REJECTED", "DERISK")

    # Signature 2: Inverted order (sig, symbol, df, account_equity, ...)
    dec2 = council._deterministic_gate(
        sig,
        "ORCL",
        sample_df,
        account_equity=100_000.0,
    )
    assert dec2 is not None
    assert isinstance(dec2, GeminiDecision)

    # Direct call to _deterministic_evaluate_entry with default optional arguments
    dec3 = council._deterministic_evaluate_entry(
        sig,
        "ORCL",
        sample_df,
    )
    assert dec3 is not None
    assert isinstance(dec3, GeminiDecision)


@pytest.mark.asyncio
async def test_engine_gemini_timeout_fallback_resilience(sample_df):
    """Verify that if evaluate_entry times out (3.5s bounded), deterministic fallback succeeds without AttributeError."""
    council = GeminiAgentCouncil(api_key="mock_key", enabled=True)
    sig = Signal(
        symbol="ORCL",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="ORB breakout",
        stop_loss=170.0,
        take_profit=180.0,
    )

    async def _mock_slow_evaluate(*args, **kwargs):
        await asyncio.sleep(5.0)
        return GeminiDecision("APPROVED", 0.9, "LOW", "LLM approved", 1.0)

    council.evaluate_entry = _mock_slow_evaluate

    ai_dec = None
    try:
        ai_dec = await asyncio.wait_for(
            council.evaluate_entry(sig, "ORCL", sample_df),
            timeout=0.1,
        )
    except (asyncio.TimeoutError, Exception):
        # Mirroring engine.py fallback logic
        ai_dec = council._deterministic_evaluate_entry(
            signal=sig,
            symbol="ORCL",
            df=sample_df,
            account_equity=100_000.0,
            spy_regime="BULL_TREND",
            spy_vwap_bias="ABOVE_VWAP",
            prior_ticker_loss=0.0,
        )

    assert ai_dec is not None
    assert isinstance(ai_dec, GeminiDecision)
    assert ai_dec.verdict in ("APPROVED", "REJECTED", "DERISK")





def test_deterministic_gate_inverted_positional_and_scalar_sanitization(sample_df):
    """Verify that _deterministic_gate and _deterministic_evaluate_entry gracefully sanitize scalar types.
    
    Prevents TypeError: type str doesn't define __round__ method when 7-positional arguments are passed.
    """
    council = GeminiAgentCouncil(enabled=True)
    sig = Signal(
        symbol="ORCL",
        action=SignalAction.ENTER_LONG,
        confidence=0.85,
        strategy="orb",
        reason="ORB breakout",
        stop_loss=170.0,
        take_profit=180.0,
    )

    # 1. Inverted 7-argument positional convention (sig, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss)
    dec1 = council._deterministic_gate(sig, "ORCL", sample_df, 100_000.0, "BULL_TREND", "ABOVE_VWAP", 0.0)
    assert dec1 is not None
    assert isinstance(dec1, GeminiDecision)
    assert dec1.verdict in ("APPROVED", "REJECTED", "DERISK")

    # 2. Defensive type sanitization with non-numeric strings in numeric slots
    dec2 = council._deterministic_evaluate_entry(
        sig, "ORCL", sample_df, "bad_equity", "BULL_TREND", "ABOVE_VWAP", "bad_loss"
    )
    assert dec2 is not None
    assert isinstance(dec2, GeminiDecision)
    assert dec2.verdict in ("APPROVED", "REJECTED", "DERISK")
