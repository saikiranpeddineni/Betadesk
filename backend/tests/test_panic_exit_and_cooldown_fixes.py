"""Tests for panic exit fixes, premature profit preservation, and win cooldown."""

import json
from collections import deque
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import Order, OrderRequest, OrderSide, OrderStatus, OrderType, Position, Signal, SignalAction, TradeRecord
from app.core.engine import TradingEngine
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskDecision, RiskManager
from app.strategies.base import StrategyContext
from app.strategies.rsi_reversion import Rsi2Reversion

NOW = datetime(2026, 9, 14, 15, 0, tzinfo=UTC)


def _make_bars(n=80, base=100.0, rsi2_val=85.0, atr_val=1.0):
    idx = pd.date_range(start="2026-09-14 14:00", periods=n, freq="1min", tz="UTC")
    df = pd.DataFrame(
        {
            "open": [base] * n,
            "high": [base + 0.5] * n,
            "low": [base - 0.5] * n,
            "close": [base] * n,
            "volume": [5000.0] * n,
            "rsi2": [rsi2_val] * n,
            "ema20": [base - 0.2] * n,
            "ema50": [base - 0.5] * n,
            "vwap": [base - 0.3] * n,
            "atr14": [atr_val] * n,
        },
        index=idx,
    )
    return df


def test_rsi_reversion_does_not_panic_exit_on_early_noise():
    """RSI(2) normalization banks half at RSI 70 once +0.5R is reached.

    Research spec (was exit 80 / +1.75R gate / full exit, which held
    winners for a normalization that rarely paid that much): below the
    +0.5R profit gate, or below RSI 70, there is no exit at all; at the
    gate it scales out half so the runner still rides, never a panic
    full exit.
    """
    strat = Rsi2Reversion()
    atr = 2.0
    entry_px = 100.0

    # Long position with entry 100.0, stop 98.0 -> risk unit 2.0,
    # so the +0.5R profit gate is a profit_dist of exactly 1.0 (101.0).
    pos = Position(
        symbol="CRM",
        qty=100,
        avg_entry_price=entry_px,
        market_price=102.0,
        stop_loss=98.0,
        strategy="rsi2_reversion",
    )
    ctx = StrategyContext(
        position=pos,
        equity=100_000.0,
        regime=None,
        now=NOW,
    )

    # 1. Below the profit gate: 100.80 = +0.4R with RSI(2) at 90.
    # Even overbought, normalization must NOT exit (or scale out) yet.
    df_early = _make_bars(n=80, base=100.80, rsi2_val=90.0, atr_val=atr)
    sig_early = strat.on_bar(ctx, "CRM", df_early)
    assert sig_early is None, "RSI normalization below +0.5R must be ignored"

    # 2. Above the profit gate but below the exit threshold:
    # 102.20 = +1.1R with RSI(2) at 65 (< 70) -> still no harvest.
    df_below_exit = _make_bars(n=80, base=102.20, rsi2_val=65.0, atr_val=atr)
    assert strat.on_bar(ctx, "CRM", df_below_exit) is None, \
        "RSI(2) below the 70 exit threshold must not trigger normalization"

    # 3. At the gate: 101.0 = exactly +0.5R with RSI(2) at exactly 70
    # -> bank half (scale-out), not a full panic exit; runner rides.
    df_target = _make_bars(n=80, base=101.0, rsi2_val=70.0, atr_val=atr)
    sig_target = strat.on_bar(ctx, "CRM", df_target)
    assert sig_target is not None
    assert sig_target.action == SignalAction.SCALE_OUT_HALF
    assert "RSI(2) profit normalization" in sig_target.reason
    assert "scale out half" in sig_target.reason


def test_universal_win_cooldown_prevents_immediate_ticker_churn():
    """Verify that winning trades enforce a 15-minute cooldown on the symbol to eliminate churn."""
    cfg = RiskConfig(
        symbol_cooldown_minutes=15,
        symbol_win_cooldown_minutes=15,
    )
    rm = RiskManager(cfg, MarketClock(always_open=True))

    def _make_trade(pnl, r_mult):
        return TradeRecord(
            symbol="AMD",
            side="long",
            qty=50,
            entry_price=100.0,
            exit_price=102.0 if pnl > 0 else (98.0 if pnl < 0 else 100.0),
            entry_at=NOW,
            exit_at=NOW,
            pnl=pnl,
            pnl_pct=2.0 if pnl > 0 else -2.0,
            r_multiple=r_mult,
            strategy="rsi2_reversion",
        )

    # 1. Winning trade (+2.0R, +$100)
    rm.on_trade_closed(_make_trade(100.0, 2.0), now=NOW)
    # Symbol must be in cooldown 5 mins later
    assert rm.is_symbol_in_cooldown("AMD", NOW + timedelta(minutes=5)) is True
    # Cooldown clears after 16 mins
    assert rm.is_symbol_in_cooldown("AMD", NOW + timedelta(minutes=16)) is False

    # 2. Scratch trade (0.0R, $0.0) must NOT trigger win or loss cooldown
    rm_scratch = RiskManager(cfg, MarketClock(always_open=True))
    rm_scratch.on_trade_closed(_make_trade(0.0, 0.0), now=NOW)
    assert rm_scratch.is_symbol_in_cooldown("AMD", NOW + timedelta(minutes=1)) is False


def test_max_order_shares_ceiling():
    """Verify that lower-priced stocks with small stop distances are capped by max_order_shares."""
    cfg = RiskConfig(
        risk_per_trade_pct=0.35,  # $350 on $100k
        max_order_shares=1500,
    )
    rm = RiskManager(cfg, MarketClock(always_open=True))

    ctx = AccountContext(
        equity=100_000.0,
        cash=50_000.0,
        buying_power=100_000.0,
        positions=[],
        day_pnl=0.0,
        session_start_equity=100_000.0,
        peak_equity=100_000.0,
        day_trades_today=0,
    )

    # $10.00 stock with 0.10 stop distance (planned risk = $350 / 0.10 = 3,500 shares)
    sig = Signal(
        symbol="ATEC",
        action=SignalAction.ENTER_LONG,
        price=10.00,
        stop_loss=9.90,
        take_profit=10.50,
        confidence=0.8,
        strategy="rsi2_reversion",
    )
    df = _make_bars(n=40, base=10.0, atr_val=0.20)

    decision = rm.evaluate_entry(sig, ctx, df)
    assert decision.approved is True
    assert decision.order is not None
    # Must be capped at max_order_shares (1500), NOT 3,500 shares
    assert decision.order.qty <= 1500  # max-order-shares cap respected


@pytest.mark.asyncio
async def test_profit_floor_breach_precision():
    """Verify that market price exactly at floor does not trigger false breach, but price below does."""
    eng = object.__new__(TradingEngine)
    eng._peak_r = {"SOFI": 2.5}
    eng._banked_1r = set()
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._trail_water = {}

    lot = SimpleNamespace(initial_risk_per_share=0.04, strategy="rsi2_reversion")
    eng.portfolio = SimpleNamespace(_lots={"SOFI": lot})
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock(return_value=None)
    eng.broker.update_stop_loss = AsyncMock(return_value=True)

    # Floor calculates at 17.47 (17.40 entry + max(2.5-1.0, 2.5*0.70) = 1.75R * 0.04 risk)
    # Case A: Market price is exactly 17.47 (at the floor). Must NOT trigger market close!
    pos_at_floor = Position(
        symbol="SOFI",
        qty=1000,
        avg_entry_price=17.40,
        market_price=17.47,
        stop_loss=17.40,
    )
    await eng._protect_open_winners([pos_at_floor], {})
    eng.broker.close_position.assert_not_called()

    # Case B: Market price slips strictly below floor (17.45 < 17.47 - 0.005). Must trigger market close!
    eng._floor_requested.clear()
    pos_below_floor = Position(
        symbol="SOFI",
        qty=1000,
        avg_entry_price=17.40,
        market_price=17.45,
        stop_loss=17.40,
    )
    await eng._protect_open_winners([pos_below_floor], {})
    eng.broker.close_position.assert_awaited_once_with("SOFI", reason="profit_floor_breached")


@pytest.mark.asyncio
async def test_engine_anti_panic_exit_guard_on_consolidation():
    """Verify that engine blocks indicator fade panic-exits when trade is in minor consolidation,
    stop loss is intact, and price holds VWAP support."""
    eng = object.__new__(TradingEngine)
    eng.broker = MagicMock()
    eng.broker.close_position = AsyncMock(return_value=None)
    eng.broker.positions = AsyncMock(return_value=[])
    eng.data = MagicMock()
    eng.risk = MagicMock()
    eng.pipeline = MagicMock()
    eng.publish = MagicMock()
    eng.insights = MagicMock()
    eng._regimes = {}
    eng._daily_sma20 = {}
    eng._mover_meta = {}
    eng._last_exits = {}
    eng._session_trade_map = MagicMock(return_value={})
    eng.clock = MagicMock(session_date=lambda now: "2026-10-06")
    eng._trail_water = {}
    eng._scaled_out_symbols = set()
    eng._peak_r = {}
    eng.gemini_council = None  # Council offline to test engine deterministic defense

    now = datetime(2026, 10, 6, 15, 20, tzinfo=UTC)
    # Trade age: 20 mins (past 15m incubation)
    opened_at = now - timedelta(minutes=20)
    # Entry 29.69, stop 29.39 ($0.30 risk), market 29.63 (-0.20R minor
    # consolidation). Stale-test update (2026-12-11): original -0.50R
    # fixture now exits deliberately; guard boundary is -0.3R
    # (thesis-break pass-through, commit 4c53179).
    pos = Position(
        symbol="HIMS",
        qty=300,
        avg_entry_price=29.69,
        market_price=29.63,
        stop_loss=29.39,
        opened_at=opened_at,
    )
    eng._current_position = AsyncMock(return_value=pos)
    eng.portfolio = SimpleNamespace(
        _lots={"HIMS": SimpleNamespace(entry_ts=opened_at, strategy="momentum", qty=300, initial_risk_per_share=0.30)}
    )

    # Strategy emits an indicator fade exit signal (e.g. EMA9 crossed back below EMA20)
    mock_strat = MagicMock()
    mock_strat.enabled = True
    mock_strat.name = "momentum"
    fade_sig = Signal(
        symbol="HIMS",
        action=SignalAction.EXIT,
        confidence=0.8,
        strategy="momentum",
        reason="EMA9 crossed back below EMA20 -- momentum faded",
        price=29.63,
    )
    mock_strat.on_bar = MagicMock(return_value=fade_sig)
    eng.strategies = [mock_strat]

    # Bar data: VWAP is 29.50 (price 29.54 is holding VWAP!), ATR is 0.15
    df = pd.DataFrame(
        {
            "open": [29.60] * 50,
            "high": [29.70] * 50,
            "low": [29.50] * 50,
            "close": [29.54] * 50,
            "vwap": [29.50] * 50,
            "atr14": [0.15] * 50,
            "volume": [5000.0] * 50,
        },
        index=pd.date_range("2026-10-06 14:00", periods=50, freq="1min", tz="UTC"),
    )
    eng.data.frame = MagicMock(return_value=df)

    await eng._evaluate_symbol("HIMS", pos, 100_000.0, now)

    # Engine must SUPPRESS the panic exit because stop is intact and VWAP is holding!
    eng.broker.close_position.assert_not_called()


@pytest.mark.asyncio
async def test_restore_state_rebuilds_session_ticker_losses_and_peak_r():
    """Verify that _restore_state reconstructs _session_ticker_losses, loss streaks,
    and runner _peak_r across process restarts."""
    eng = object.__new__(TradingEngine)
    eng.mode = "paper"
    eng.clock = MarketClock(always_open=True)
    eng.db = MagicMock()
    eng.portfolio = PortfolioTracker()
    eng.risk = RiskManager(RiskConfig(), eng.clock)
    eng._session_ticker_losses = {}
    eng._peak_r = {}
    eng._active_stops = {}
    eng.recent_orders = deque()

    today_date = eng.clock.session_date()
    # Mock database returning a prior losing trade for VST today and NBIS entry order
    nbis_entry_order = Order(
        id="order-nbis-entry",
        symbol="NBIS",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        qty=88,
        price=245.00,
        stop_loss=241.40,
        strategy="orb",
        status=OrderStatus.FILLED,
        placed_at=datetime.combine(today_date, datetime.min.time(), tzinfo=UTC) + timedelta(hours=17),
    )
    eng.db.equity_history = MagicMock(return_value=[])
    eng.db.recent_orders = MagicMock(return_value=[json.loads(nbis_entry_order.model_dump_json())])
    eng.db.get_last_strategy = MagicMock(return_value="orb")

    loss_trade = TradeRecord(
        symbol="VST",
        side="long",
        qty=136,
        entry_price=158.73,
        exit_price=157.67,
        entry_at=datetime.combine(today_date, datetime.min.time(), tzinfo=UTC) + timedelta(hours=17),
        exit_at=datetime.combine(today_date, datetime.min.time(), tzinfo=UTC) + timedelta(hours=18),
        pnl=-144.16,
        pnl_pct=-0.67,
        r_multiple=-1.0,
        strategy="orb",
    )
    eng.db.recent_trades = MagicMock(return_value=[json.loads(loss_trade.model_dump_json())])

    # Mock open position on NBIS that was entered at 245.00 with stop at 241.40 ($3.60 risk), current px 250.40
    nbis_pos = Position(
        symbol="NBIS",
        qty=88,
        avg_entry_price=245.00,
        market_price=250.40,
        stop_loss=251.54,
        opened_at=datetime.now(UTC) - timedelta(hours=2),
        strategy="orb",
    )
    eng.broker = MagicMock()
    eng.broker.positions = AsyncMock(return_value=[nbis_pos])

    # Bar history shows NBIS peaked at 252.20 (+2.0R) earlier
    bar_df = pd.DataFrame(
        {
            "high": [248.0, 252.20, 250.40],
            "low": [245.0, 247.0, 249.50],
            "close": [247.5, 251.5, 250.40],
        },
        index=[
            datetime.now(UTC) - timedelta(minutes=90),
            datetime.now(UTC) - timedelta(minutes=45),
            datetime.now(UTC) - timedelta(minutes=5),
        ],
    )
    eng.data = MagicMock()
    eng.data.frame = MagicMock(return_value=bar_df)

    account = SimpleNamespace(equity=100_000.0)
    await eng._restore_state("paper", account)

    # 1. VST's loss memory must be reconstructed
    assert "VST" in eng._session_ticker_losses
    assert eng._session_ticker_losses["VST"]["loss_count"] == 1
    assert eng._session_ticker_losses["VST"]["total_loss"] == pytest.approx(-144.16)
    assert eng.risk.symbol_loss_streaks["VST"] == 1

    # 2. NBIS's peak R must be reconstructed from historical high (252.20 -> +2.0R)
    assert "NBIS" in eng._peak_r
    expected_peak_r = (252.20 - 245.00) / (245.00 - 241.40)
    assert eng._peak_r["NBIS"] == pytest.approx(expected_peak_r, rel=1e-2)
    assert eng._active_stops["NBIS"] == pytest.approx(251.54)


@pytest.mark.asyncio
async def test_alpaca_update_stop_loss_monotonic_ratchet():
    """Verify that alpaca.update_stop_loss refuses to downgrade an existing active stop order."""
    from app.brokers.alpaca import AlpacaBroker

    broker = object.__new__(AlpacaBroker)
    broker._client = MagicMock()
    broker._meta = {}
    broker._working_entry_ids = set()

    # Active stop order on Alpaca is currently at 251.54
    mock_order = SimpleNamespace(id="stop-123", qty=88, side="sell", type="stop", stop_price="251.54")
    broker._client.get_orders = MagicMock(return_value=[mock_order])

    # Position is long with market price comfortably above both stops
    pos = SimpleNamespace(qty="88", current_price="253.00")
    broker._client.get_open_position = MagicMock(return_value=pos)

    # Case A: Attempting to downgrade stop to 250.81 must be REFUSED and return True without calling replace
    result_lower = await broker.update_stop_loss("NBIS", 250.81)
    assert result_lower.ok and result_lower.status.value == 'already_better'
    broker._client.replace_order_by_id.assert_not_called()

    # Case B: Upgrading stop to 251.80 is accepted and replaces order
    broker._client.replace_order_by_id.return_value = SimpleNamespace(id="stop-456")
    result_higher = await broker.update_stop_loss("NBIS", 251.80)
    assert result_higher.ok
    broker._client.replace_order_by_id.assert_called_once()


def test_risk_manager_derisks_symbol_after_max_daily_losses():
    """No-halt: symbol at max daily losses sizes down, never locks out."""
    cfg = RiskConfig(symbol_max_daily_losses=2)
    rm = RiskManager(cfg, MarketClock(always_open=True))
    rm.symbol_loss_streaks["MU"] = 2
    # True daily P&L semantics (sweep B): lockout needs net-negative day.
    rm.symbol_daily_loss_count["MU"] = 2
    rm.symbol_daily_pnl["MU"] = -450.0

    sig = Signal(symbol="MU", action=SignalAction.ENTER_LONG, price=100.0, stop_loss=98.0, strategy="momentum", confidence=0.8)
    ctx = AccountContext(
        equity=100_000.0, cash=50_000.0, buying_power=100_000.0, positions=[],
        day_pnl=-300.0, session_start_equity=100_000.0, peak_equity=100_000.0, day_trades_today=2
    )
    df = pd.DataFrame({"close": [100.0]*10, "volume": [1000.0]*10, "vwap": [99.0]*10})

    dec = rm.evaluate_entry(sig, ctx, df)
    assert dec.approved is True, dec.reason
    assert dec.order.qty >= 1


def test_repeat_ticker_loss_structural_reentry_unlock():
    """Verify Gemini Council allows repeat ticker re-entry upon structural trend reclamation."""
    from app.ai.gemini_agent import GeminiAgentCouncil
    council = GeminiAgentCouncil()
    
    idx = pd.date_range("2026-10-06 14:00", periods=50, freq="1min", tz="UTC")
    # Base frame with bullish structure: close > vwap, ema9 > ema20, vol_z = 0.8
    df_reclaimed = pd.DataFrame({
        "open": [100.0] * 50,
        "high": [101.5] * 50,
        "low": [99.5] * 50,
        "close": [101.0] * 50,
        "volume": [10000.0] * 50,
        "vwap": [100.2] * 50,
        "ema9": [100.8] * 50,
        "ema20": [100.4] * 50,
        "vol_z": [1.2] * 50,
        "atr14": [0.6] * 50,
        "rsi14": [55.0] * 50,
    }, index=idx)
    
    sig = Signal(symbol="TLN", action=SignalAction.ENTER_LONG, price=101.0, stop_loss=99.8, strategy="momentum", confidence=0.85)
    
    # 1. Structural reclamation with prior loss -> APPROVED or DERISK (allowed with positive size multiplier)
    dec = council._deterministic_evaluate_entry(
        signal=sig, symbol="TLN", df=df_reclaimed, account_equity=100000.0,
        spy_regime=None, spy_vwap_bias=None, prior_ticker_loss=150.0
    )
    assert dec.verdict in ("APPROVED", "DERISK")
    assert dec.recommended_size_multiplier > 0.0
    
    # 2. Below VWAP or choppy (not reclaimed) -> REJECTED
    df_broken = df_reclaimed.copy()
    df_broken["close"] = 99.8  # below VWAP (100.2)
    dec_broken = council._deterministic_evaluate_entry(
        signal=sig, symbol="TLN", df=df_broken, account_equity=100000.0,
        spy_regime=None, spy_vwap_bias=None, prior_ticker_loss=150.0
    )
    assert dec_broken.verdict == "DERISK" and dec_broken.recommended_size_multiplier == 0.30
    assert "Repeat ticker loss guard" in dec_broken.reason


def test_strategy_blocked_today_cooling_window():
    """Verify strategy_blocked_today unlocks after 15m cooling even if earlier trade took a loss."""
    from datetime import datetime, UTC
    from app.core.domain import Regime
    now = datetime(2026, 10, 6, 15, 0, tzinfo=UTC)
    
    # Trade exited 5 mins ago (< 15 mins) -> BLOCKED
    ctx_hot = StrategyContext(
        position=None, equity=100000.0, regime=Regime.TREND_UP, now=now,
        trades_today_by_strategy={"trend_pullback": {"AMD": -100.0}},
        last_trade_exit_at={("trend_pullback", "AMD"): now - timedelta(minutes=5)}
    )
    assert ctx_hot.strategy_blocked_today("trend_pullback", "AMD") is True
    
    # Trade exited 20 mins ago (>= 15 mins) -> UNLOCKED
    ctx_cooled = StrategyContext(
        position=None, equity=100000.0, regime=Regime.TREND_UP, now=now,
        trades_today_by_strategy={"trend_pullback": {"AMD": -100.0}},
        last_trade_exit_at={("trend_pullback", "AMD"): now - timedelta(minutes=20)}
    )
    assert ctx_cooled.strategy_blocked_today("trend_pullback", "AMD") is False





def test_orb_sofi_shakeout_prevention():
    """Verify that ORB does not dump a trade on minor VWAP dip when structural stop is intact."""
    from app.strategies.orb import OpeningRangeBreakout
    from app.strategies.base import StrategyContext
    from app.strategies.events import detect_event_and_facts
    from app.core.domain import Position, SignalAction
    import pandas as pd
    from datetime import datetime, timedelta, UTC

    strat = OpeningRangeBreakout()
    now = datetime(2026, 10, 29, 15, 0, tzinfo=UTC)
    pos = Position(
        symbol="SOFI",
        qty=1232,
        avg_entry_price=17.47,
        market_price=17.38,
        stop_loss=17.27,
        strategy="orb",
        initial_qty=1232,
        opened_at=now - timedelta(minutes=10),
    )

    # 1. Price is at 17.42 (pullback remains above VWAP 17.41, holding support)
    df_minor_dip = pd.DataFrame(
        {
            "open": [17.40] * 50,
            "high": [17.45] * 50,
            "low": [17.41] * 50,
            "close": [17.42] * 50,
            "vwap": [17.41] * 50,
            "atr14": [0.05] * 50,
            "volume": [50000.0] * 50,
        },
        index=pd.date_range("2026-10-29 14:00", periods=50, freq="1min", tz="UTC"),
    )
    event, facts = detect_event_and_facts("SOFI", df_minor_dip)
    ctx = StrategyContext(
        position=pos,
        equity=100000.0,
        regime=None,
        now=now,
        event_type=event,
        facts=facts,
    )

    sig1 = strat.on_bar(ctx, "SOFI", df_minor_dip)
    assert sig1 is None, "Price holding VWAP support must NOT trigger exit"

    # 2. Confirmed breakdown: close drops below VWAP = 17.28
    df_breakdown = pd.DataFrame(
        {
            "open": [17.35] * 50,
            "high": [17.35] * 50,
            "low": [17.25] * 50,
            "close": [17.28] * 50,
            "vwap": [17.41] * 50,
            "atr14": [0.05] * 50,
            "volume": [50000.0] * 50,
        },
        index=pd.date_range("2026-10-29 14:00", periods=50, freq="1min", tz="UTC"),
    )
    event2, facts2 = detect_event_and_facts("SOFI", df_breakdown)
    ctx2 = StrategyContext(
        position=pos,
        equity=100000.0,
        regime=None,
        now=now,
        event_type=event2,
        facts=facts2,
    )

    # Bar 1: buffers
    sig_b1 = strat.on_bar(ctx2, "SOFI", df_breakdown)
    assert sig_b1 is None
    # Bar 2: confirms
    sig_b2 = strat.on_bar(ctx2, "SOFI", df_breakdown.shift(1, freq="min"))
    assert sig_b2 is not None and sig_b2.action == SignalAction.EXIT
    assert "Momentum faded" in sig_b2.reason


def test_gemini_rejects_sub_zero_volume_breakout():
    """Verify that Gemini deterministic entry rejects breakouts with negative volume z-scores."""
    from app.ai.gemini_agent import GeminiAgentCouncil
    from app.core.domain import Signal, SignalAction
    import pandas as pd

    council = GeminiAgentCouncil(enabled=True, api_key=None)
    sig = Signal(symbol="MRNA", action=SignalAction.ENTER_LONG, confidence=0.85, strategy="orb", price=100.0)

    # df with vol_z = -0.25 (negative volume breakout)
    df_trap = pd.DataFrame(
        {
            "open": [99.0, 100.0],
            "high": [100.2, 100.5],
            "low": [98.5, 99.8],
            "close": [99.5, 100.0],
            "volume": [1000.0, 1000.0],
            "vwap": [99.2, 99.4],
            "vol_z": [-0.5, -0.25],
            "rsi14": [55.0, 56.0],
            "atr14": [1.0, 1.0],
            "ema9": [99.5, 99.8],
            "ema20": [99.0, 99.2],
        }
    )

    dec_trap = council._deterministic_evaluate_entry(
        signal=sig, symbol="MRNA", df=df_trap, account_equity=100000.0,
        spy_regime=None, spy_vwap_bias=None, prior_ticker_loss=0.0
    )
    assert dec_trap.verdict == "DERISK" and dec_trap.recommended_size_multiplier == 0.30
    assert dec_trap.trap_risk == "HIGH"
    assert "Sub-average volume" in dec_trap.reason

    # df with vol_z = +1.50 (institutional expansion)
    df_valid = df_trap.copy()
    df_valid["vol_z"] = [0.5, 1.50]
    dec_valid = council._deterministic_evaluate_entry(
        signal=sig, symbol="MRNA", df=df_valid, account_equity=100000.0,
        spy_regime=None, spy_vwap_bias=None, prior_ticker_loss=0.0
    )
    assert dec_valid.verdict == "APPROVED"
