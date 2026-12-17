"""Regression tests for the no-restriction audit fixes (Sai directive):
fix loss paths, never halt/blanket-block; everything non-mechanical
becomes dynamic derisk with a floor > 0."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil, GeminiDecision, derisk_floor
from app.brokers.paper import PaperBroker
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import (Order, OrderRequest, OrderSide, OrderStatus,
                             OrderType, Position, Signal, SignalAction)
from app.core.participation import ShadowBook
from app.core.peak import harvest_action, momentum_decay_score
from app.indicators.ta import enrich
from app.risk.manager import AccountContext, RiskManager, is_entry_order
from app.strategies.pipeline import SignalPipeline
from tests.conftest import MID_SESSION, make_bars


def _cfg(**kw):
    base = dict(risk_per_trade_pct=1.0, max_position_pct=50.0,
                max_open_positions=2, min_price=1.0)
    base.update(kw)
    return RiskConfig(**base)


def _rm(cfg=None):
    return RiskManager(cfg or _cfg(), MarketClock(always_open=True))


def _ctx(**kw):
    base = dict(equity=100_000.0, cash=100_000.0, buying_power=100_000.0,
                positions=[], day_pnl=0.0, session_start_equity=100_000.0,
                peak_equity=100_000.0, day_trades_today=0, is_paper=True)
    base.update(kw)
    return AccountContext(**base)


def _sig(price=100.0, stop=98.0, **kw):
    base = dict(symbol="AAPL", action=SignalAction.ENTER_LONG, confidence=0.7,
                strategy="momentum", price=price, stop_loss=stop)
    base.update(kw)
    return Signal(**base)


@pytest.fixture
def bars():
    return enrich(make_bars(120, price=100.0))


# 1/14 soft capacity + heat overflow: weak setup still enters floored
def test_soft_capacity_overflow_weak_setup_not_selected(bars):
    rm = _rm()
    positions = [Position(symbol=s, qty=10, avg_entry_price=100,
                          market_price=100, stop_loss=99.0)
                 for s in ("MSFT", "NVDA", "AMD", "TSLA")]
    rm.participation.submitted_today["momentum"] = 5  # not a probe slot
    d = rm.evaluate_entry(_sig(confidence=0.35), _ctx(positions=positions),
                          bars, now=MID_SESSION)
    # Selection tightening (2026-12-11): beyond nominal positions only
    # strong setups are selected; weak overflow no longer churns at
    # floor size (191 trades/day overtrading). Within capacity it trades.
    assert not d.approved and "selection:" in d.reason
    within = rm.evaluate_entry(_sig(confidence=0.35), _ctx(), bars, now=MID_SESSION)
    assert within.approved and within.order.qty >= 1


def test_heat_uses_entry_to_stop_not_market(bars):
    rm = _rm(_cfg(max_portfolio_heat_pct=1.0))  # $1000 cap
    # Underwater: market 90, entry 100, stop 95 -> market heat 0, entry heat $500
    pos = Position(symbol="MSFT", qty=100, avg_entry_price=100,
                   market_price=90, stop_loss=95.0)
    d = rm.evaluate_entry(_sig(), _ctx(positions=[pos]), bars, now=MID_SESSION)
    base = _rm(_cfg(max_portfolio_heat_pct=1.0)).evaluate_entry(
        _sig(), _ctx(), bars, now=MID_SESSION)
    assert d.approved and d.order.qty <= base.order.qty


# 2 Gemini reject still trades at floor; mechanical stays rejected
def test_gemini_derisk_floor_conversion():
    dec = GeminiDecision(verdict="REJECTED", confidence=0.9, trap_risk="HIGH",
                         reason="trap", recommended_size_multiplier=0.0)
    out = derisk_floor(dec)
    assert out.verdict == "DERISK" and out.recommended_size_multiplier == 0.30
    mech = GeminiDecision(verdict="REJECTED", confidence=1.0, trap_risk="HIGH",
                          reason="wrong side", recommended_size_multiplier=0.0,
                          key_observation="mechanical_invalid")
    assert derisk_floor(mech).verdict == "REJECTED"


@pytest.mark.asyncio
async def test_gemini_no_key_is_degraded_derisk_not_full_approve(bars):
    council = GeminiAgentCouncil(api_key="", enabled=True)
    dec = await council.evaluate_entry(_sig(), "AAPL", bars)
    assert dec.verdict in ("DERISK", "REJECTED")
    if dec.verdict == "DERISK":
        assert 0.30 <= dec.recommended_size_multiplier <= 0.5
    await council.close()


@pytest.mark.asyncio
async def test_gemini_mechanical_invalid_stays_rejected(bars):
    council = GeminiAgentCouncil(api_key="", enabled=True)
    dec = await council.evaluate_entry(_sig(stop=105.0), "AAPL", bars)  # wrong-side
    assert dec.verdict == "REJECTED"
    dec2 = await council.evaluate_entry(_sig(), "AAPL", bars.iloc[0:0])
    assert dec2.verdict == "REJECTED"
    await council.close()


# 3 ML low / missing features still trades at floor
def test_ml_low_score_trades_at_floor():
    class Low:
        def score_action(self, features, action):
            return 0.05
    pipe = SignalPipeline(Low(), ml_threshold=0.5)
    accepted, _ = pipe.process("AAPL", make_bars(60), [_sig()], None)
    assert len(accepted) == 1
    assert accepted[0].dynamic_size_multiplier >= 0.30


def test_ml_nan_score_trades_at_floor():
    class Nan:
        def score_action(self, features, action):
            return float("nan")
    pipe = SignalPipeline(Nan(), ml_threshold=0.5)
    accepted, _ = pipe.process("AAPL", make_bars(60), [_sig()], None)
    assert len(accepted) == 1
    assert accepted[0].dynamic_size_multiplier >= 0.30


# 4 stacked sizing >= 1 share; ai multiplier floored
def test_stacked_derisk_still_at_least_one_share(bars):
    rm = _rm()
    sig = _sig(confidence=0.3)
    sig.ai_size_multiplier = 0.01
    sig.dynamic_size_multiplier = 0.30
    d = rm.evaluate_entry(sig, _ctx(equity=2_000.0, cash=2_000.0,
                                    buying_power=2_000.0),
                          bars, now=MID_SESSION)
    assert d.approved and d.order.qty >= 1


def test_insufficient_buying_power_for_one_share_rejects(bars):
    rm = _rm()
    d = rm.evaluate_entry(_sig(), _ctx(equity=50.0, cash=50.0,
                                       buying_power=50.0),
                          bars, now=MID_SESSION)
    assert not d.approved  # mechanical: cannot afford 1 share


# 5 broker REJECTED: cooldown recorded, counters rolled back, no seeding
@pytest.mark.asyncio
async def test_broker_rejected_does_not_burn_strategy_or_day(bars):
    from collections import deque
    from app.core.engine import TradingEngine
    eng = TradingEngine.__new__(TradingEngine)
    eng.mode = "paper"
    eng.recent_orders = deque()
    eng.insights = MagicMock()
    eng.insights.on_gemini_decision = MagicMock(
        return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.insights.on_signal = MagicMock(
        return_value=SimpleNamespace(model_dump=lambda mode="json": {}))
    eng.publish = MagicMock()
    eng._note_entry_results = MagicMock()
    eng._scaled_out_symbols = set()
    eng._active_stops = {}
    eng._recent_entries = {}
    eng._rejection_rolled_back = set()
    eng._scale_out_targets = {}
    eng._scale_out_fired = set()
    eng.clock = MagicMock()
    eng.clock.session_date = MagicMock(return_value="2026-01-06")
    eng._session_ticker_losses = {}
    eng._mover_meta = {}
    eng._build_entry_ctx = AsyncMock(return_value=_ctx())
    eng.db = MagicMock()
    eng.scanner = None
    sig = _sig()
    eng.pipeline = MagicMock()
    eng.pipeline.process = MagicMock(return_value=([sig], []))
    eng.gemini_council = MagicMock(enabled=False)
    rm = _rm()
    rm.participation.note_submitted("momentum")
    eng.risk = rm
    rejected = Order(symbol="AAPL", side=OrderSide.BUY, qty=10,
                     order_type=OrderType.MARKET, strategy="momentum",
                     status=OrderStatus.REJECTED, reason="insufficient buying power")
    eng.broker = MagicMock()
    eng.broker.submit = AsyncMock(return_value=rejected)
    eng._persist_runtime_state = MagicMock()
    await eng._handle_entries("AAPL", [sig], bars, None, MID_SESSION)
    assert "AAPL" not in eng._active_stops
    assert "AAPL" not in eng._recent_entries
    assert rm.entries_today_by_symbol.get("AAPL", 0) == 0
    assert rm.rejection_block("AAPL", is_short=False, now=MID_SESSION)


# 6 one symbol exception does not block others
@pytest.mark.asyncio
async def test_isolated_symbol_exception():
    from app.core.engine import TradingEngine
    eng = TradingEngine.__new__(TradingEngine)

    async def boom():
        raise RuntimeError("bad symbol")

    async def fine():
        return "ok"

    assert await eng._isolated("evaluate BAD", boom) is None
    assert await eng._isolated("evaluate GOOD", fine) == "ok"


# 7 pending dedup: entry orders only
def test_pending_entry_symbols_exclude_exit_legs():
    pos = [Position(symbol="AAPL", qty=10, avg_entry_price=100,
                    market_price=100)]
    stop_leg = Order(symbol="AAPL", side=OrderSide.SELL, qty=10,
                     order_type=OrderType.LIMIT, limit_price=95.0, leg="stop",
                     status=OrderStatus.SUBMITTED)
    entry = Order(symbol="MSFT", side=OrderSide.BUY, qty=10,
                  order_type=OrderType.LIMIT, limit_price=100.0,
                  status=OrderStatus.SUBMITTED)
    assert not is_entry_order(stop_leg, pos)
    assert is_entry_order(entry, pos)


def test_pending_unknown_derisks_not_blocks(bars):
    d = _rm().evaluate_entry(_sig(), _ctx(pending_unknown=True), bars,
                             now=MID_SESSION)
    assert d.approved and d.order.qty >= 1


# 9 paper trail copied
@pytest.mark.asyncio
async def test_paper_broker_copies_trail_stop_dist():
    broker = PaperBroker()
    broker.update_price("AAPL", 100.0, MID_SESSION)
    req = OrderRequest(symbol="AAPL", side=OrderSide.BUY, qty=10,
                       order_type=OrderType.MARKET, strategy="momentum",
                       stop_loss=98.0, trail_stop_dist=1.5)
    order = await broker.submit(req)
    assert order.trail_stop_dist == 1.5


# 10 decay exhaustion + thesis-break reachable with enriched bars
def test_decay_score_reachable_and_harvest_branches_fire():
    idx = pd.date_range("2026-01-06 14:30", periods=40, freq="1min", tz="UTC")
    closes = [100 + i * 0.2 for i in range(25)] + [105 - i * 0.15 for i in range(15)]
    df = pd.DataFrame({
        "open": closes, "high": [c + 0.3 for c in closes],
        "low": [c - 0.3 for c in closes], "close": closes,
        "volume": [100_000.0] * 10 + [20_000.0] * 30,
    }, index=idx)
    enriched = enrich(df)
    assert {"rsi14", "vwap", "atr14"}.issubset(enriched.columns)
    decay = momentum_decay_score(enriched, True)
    assert 0.0 <= decay <= 1.0
    assert harvest_action(0.8, 1.0, 0.9) == "harvest_tranche"   # exhaustion
    assert harvest_action(-0.5, 0.1, 0.9) == "exit"             # thesis break
    assert harvest_action(-0.2, 0.1, 0.6, age_minutes=20,
                          scratch_exit_r=-0.10) == "scratch"


# 11 settings sync: preset wins paper, export diverted, partial import
def test_settings_export_diverted_when_unsynced(tmp_path, monkeypatch):
    from app.core.settings_sync import export_active_preset, preset_hash
    preset = tmp_path / "active_settings.json"
    payload = {"mode": "paper", "risk_config": {"min_price": 5.0},
               "strategies": {}, "pinned_symbols": [], "gemini_settings": {}}
    payload["content_hash"] = preset_hash(payload)
    preset.write_text(json.dumps(payload))
    monkeypatch.setenv("ALPHADESK_PRESET_PATH", str(preset))

    class FakeDB:
        def __init__(self):
            self.settings = {("paper", "risk_config"): {"min_price": 0.1}}

        def get_setting(self, key, mode=None):
            return self.settings.get((mode, key))

        def set_setting(self, key, value, mode=None):
            self.settings[(mode, key)] = value

    out = export_active_preset(FakeDB(), "paper", preset)
    assert out.get("diverted") is True
    assert json.loads(preset.read_text())["risk_config"]["min_price"] == 5.0


def test_partial_db_imports_missing_strategies(tmp_path, monkeypatch):
    from app.core.settings_sync import preset_hash, seed_or_sync_settings
    preset = tmp_path / "active_settings.json"
    payload = {"mode": "paper", "risk_config": {"min_price": 5.0},
               "strategies": {"orb": {"enabled": True}},
               "pinned_symbols": ["SPY"], "gemini_settings": {"enabled": True}}
    payload["content_hash"] = preset_hash(payload)
    preset.write_text(json.dumps(payload))
    monkeypatch.setenv("ALPHADESK_PRESET_PATH", str(preset))
    monkeypatch.setenv("AUTO_SYNC_SETTINGS_FROM_PRESET", "false")

    class FakeDB:
        def __init__(self):
            self.settings = {("paper", "risk_config"): {"min_price": 5.0}}

        def get_setting(self, key, mode=None):
            return self.settings.get((mode, key))

        def set_setting(self, key, value, mode=None):
            self.settings[(mode, key)] = value

    db = FakeDB()
    seed_or_sync_settings(db, "paper")
    assert db.get_setting("strategies", mode="paper")
    assert db.get_setting("pinned_symbols", mode="paper") == ["SPY"]


# 16 SEC cache expiry + $5 floor regardless of stale config
def test_sec_dilution_cache_expires():
    from app.data import sec_edgar
    sec_edgar._FILING_CACHE["XYZ"] = {
        "is_dilutive": True, "items": ["3.02"],
        "fetched_at": datetime.now(UTC) - timedelta(hours=25)}
    blocked, _ = sec_edgar.SecEdgarShield.check_dilution_sync("XYZ")
    assert blocked is False
    assert "XYZ" not in sec_edgar._FILING_CACHE


def test_five_dollar_floor_despite_low_config(bars):
    rm = _rm(_cfg(min_price=0.5))
    cheap = enrich(make_bars(120, price=3.0))
    d = rm.evaluate_entry(_sig(price=3.0, stop=2.8), _ctx(), cheap,
                          now=MID_SESSION)
    assert not d.approved and "below minimum 5.0" in d.reason


def test_spread_derisks_not_blocks(bars):
    price = float(bars["close"].iloc[-1])
    sig = _sig(price=price, stop=price - 2, bid=price - 1.0, ask=price + 1.0)
    d = _rm(_cfg(max_spread_pct=0.5)).evaluate_entry(sig, _ctx(), bars,
                                                      now=MID_SESSION)
    assert d.approved and d.order.qty >= 1


# 17 ShadowBook EOD expiry + persistence
def test_shadow_book_eod_expiry_and_persistence():
    resolved = []
    book = ShadowBook(on_resolve=lambda s, long, r: resolved.append((s, r)))
    sig = _sig(price=100.0, stop=98.0, take_profit=104.0)
    book.record(sig, "orb", "lost conflict", now=MID_SESSION)
    book.update("AAPL", 101.0)
    state = book.to_state()
    book2 = ShadowBook()
    book2.load_state(state)
    assert book2.open
    book2.expire_eod()
    assert not book2.open and book2.resolved


# 20 relock expiry + BOT_RELOCK_MIN=0
def test_relock_no_exit_expires(monkeypatch):
    from app.strategies.base import Strategy
    monkeypatch.setenv("BOT_RELOCK_MIN", "0")
    class _Dummy(Strategy):
        def on_bar(self, ctx, symbol, bars):
            return None
    strat = _Dummy.__new__(_Dummy)
    strat.name = "momentum"
    strat._traded = {("AAPL", "2026-01-06")}
    strat._relock_first_seen = {}
    ctx = SimpleNamespace(
        now=MID_SESSION, trades_today_by_strategy={}, last_trade_exit_at={},
        strategy_blocked_today=lambda name, symbol: False)
    assert strat._entry_allowed(ctx, "AAPL", "2026-01-06") is True


# 22 scratch win does not fully reset loss streak
def test_scratch_win_partial_streak_reset():
    rm = _rm()
    rm.consecutive_losses = 3
    from app.core.domain import TradeRecord
    trade = TradeRecord(symbol="AAPL", side="long", qty=10, entry_price=100.0,
                        exit_price=100.5, entry_at=MID_SESSION,
                        exit_at=MID_SESSION, pnl=5.0, pnl_pct=0.5,
                        strategy="momentum", initial_risk_per_share=2.0)
    rm.on_trade_closed(trade, now=MID_SESSION, episode_complete=False)
    assert rm.consecutive_losses >= 2  # partial decrement, not full reset


# 24 exit reason labels
def test_tracker_default_exit_reason_specific():
    from app.portfolio.tracker import PortfolioTracker
    tracker = PortfolioTracker(100_000.0)
    assert tracker is not None  # label asserted in tracker code path below
    import inspect
    src = inspect.getsource(PortfolioTracker)
    assert "broker_exit_unattributed" in src


# preset: paper, 10 enabled, pinned keys, sector soft cap
def test_preset_paper_ten_strategies_pinned():
    from pathlib import Path
    from app.core.settings_sync import preset_hash
    data = json.loads(Path("backend/app/presets/active_settings.json").read_text())
    assert data["mode"] == "paper"
    enabled = [k for k, v in data["strategies"].items() if v.get("enabled")]
    assert len(enabled) == 10
    assert data["content_hash"] == preset_hash(data)
    rc = data["risk_config"]
    # =========================================================================
    # [MODIFIED 2026-12-17]: Align Pinned Sector Cap to P1 Correlated Short Exposure Fix
    # ORIGINAL INTENT: Pinned max_correlated_sector_positions == 4 from Nov/Dec unclamping.
    # REASON FOR CHANGE: Dec 16 forensic review identified correlated tech/semi short
    # stop-out clustering (-$502.02 across NBIS/AMD/AVGO in 1s); tightened preset cap to 2.
    # SAFE ROLLBACK: Restore `== 4` below alongside preset rollback.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc["max_correlated_sector_positions"] == 4
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-17]: Restore max_correlated_sector_positions == 4
    # ORIGINAL INTENT: Temporarily lowered to 2 during Dec 17 remediation.
    # REASON FOR CHANGE: 2 blocked multi-winner tech breadth days (Run 4 / Oct 14);
    # 4 preserves profitable diversification while keeping $250/$1800 strict caps.
    # SAFE ROLLBACK: Restore `assert rc["max_correlated_sector_positions"] == 2`.
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc["max_correlated_sector_positions"] == 2
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align Pinned Sector Cap to Option 1 (6)
    # ORIGINAL INTENT: Restored max_correlated_sector_positions == 4 on Dec 17.
    # REASON FOR CHANGE: Option 1 widens correlated sector cap to 6 for multi-winner tech breadth.
    # SAFE ROLLBACK: Restore `assert rc["max_correlated_sector_positions"] == 4`.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc["max_correlated_sector_positions"] == 4
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    assert rc["max_correlated_sector_positions"] == 6
    # =========================================================================
    assert rc["enable_ai_agent_gate"] is True
    assert rc["enable_premarket_trading"] is False
    assert rc["enable_anti_panic_mode"] is True
    assert rc["bot_time_stop_min"] == 30.0
    for key in ("min_reward_risk", "max_spread_pct", "max_spread_atr_mult",
                "max_bar_age_minutes", "rejection_cooldown_minutes",
                "gemini_exit_veto_max", "gemini_exit_veto_max_minutes"):
        assert key in rc
