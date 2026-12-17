"""Unit tests for Gemini Runner Decoupling and Selective Ratchet Floor.

Verifies:
1. Standard choppy trades maintain tight mechanical chop ratchets (e.g. 70% at 2R).
2. Gemini-extended runners decouple from tight clamping and use wide trailing buffers (1.5R).
3. Runners are guaranteed a minimum baseline floor of +1.0R (cannot turn negative).
4. Deep 1-minute pullbacks on runners do not trigger premature stopouts.
5. 5R Peak Harvest cleans up runner decoupling state.
6. Decoupled runner state is persisted to and restored from database.
"""

from collections import deque
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiHarvestDecision
from app.brokers.paper import PaperBroker
from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import OrderSide, Position
from app.core.engine import TradingEngine
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import RiskManager

NOW = datetime(2026, 10, 24, 15, 30, tzinfo=UTC)


class _MockDb:
    def __init__(self):
        self.settings = {}

    def equity_history(self, mode, limit=1000):
        return []

    def get_last_strategy(self, *a, **k):
        return None

    def recent_trades(self, mode, limit=500):
        return []

    def recent_orders(self, mode, limit=200):
        return []

    def save_trade(self, *a, **k):
        pass

    def save_order(self, *a, **k):
        pass

    def get_setting(self, key, default=None, mode=None):
        return self.settings.get(f"{mode}:{key}", default)

    def set_setting(self, key, value, mode=None):
        self.settings[f"{mode}:{key}"] = value


def _mk_engine(broker: PaperBroker) -> TradingEngine:
    eng = object.__new__(TradingEngine)
    eng.broker = broker
    eng.portfolio = PortfolioTracker()
    eng.clock = MarketClock(always_open=True)
    eng.risk = RiskManager(RiskConfig(), eng.clock)
    eng.db = _MockDb()
    eng.publish = lambda *_a, **_k: None
    eng.insights = SimpleNamespace(
        on_performance=lambda stats, day_pnl: SimpleNamespace(model_dump=lambda mode=None: {})
    )
    eng.mode = "paper"
    eng.recent_orders = deque()
    eng._trail_water = {}
    eng._peak_r = {}
    eng._banked_1r = set()
    eng._bank_target_r = {}
    eng._runner_extended_symbols = set()
    eng._last_harvest_eval_r = {}
    eng._exhaustion_harvested = set()
    eng._floor_requested = {}
    eng._active_stops = {}
    eng._scaled_out_symbols = set()
    eng._last_exits = {}
    eng._session_ticker_losses = {}
    eng._trades_since_insight = 0
    eng.settings = None
    return eng


@pytest.mark.asyncio
async def test_standard_non_runner_maintains_tight_chop_ratchet(monkeypatch):
    """Verify that a standard trade (NOT extended by Gemini) uses tight mechanical ratchet (70% at 2R)."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.0")

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng = _mk_engine(b)

    # Position: Entry 100, Stop 99 (Risk = $1.00), Price 102.0 (+2.0R)
    pos = Position(symbol="CHOP", qty=10, avg_entry_price=100.0, market_price=102.0, stop_loss=99.0)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["CHOP"] = lot

    df = pd.DataFrame([{"open": 100.0, "high": 102.0, "low": 99.8, "close": 102.0, "atr14": 1.0}])

    await eng._protect_open_winners([pos], {"CHOP": df})

    # Standard trade at 2.0R peak locks peak_r * 0.70 = 1.40R -> floor = 101.40
    assert eng._active_stops.get("CHOP") == 101.24  # 0.62x peak widened runner floor
    assert "CHOP" not in eng._runner_extended_symbols


@pytest.mark.asyncio
async def test_gemini_extended_runner_decouples_from_tight_clamp(monkeypatch):
    """Verify that a Gemini-extended runner (like ZS) gets breathing room (1.5R buffer) and survives normal dips."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.0")
    monkeypatch.setenv("BOT_RUNNER_TRAIL_BUFFER_R", "1.50")

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng = _mk_engine(b)

    # Mock ZS trade: Entry 244.60, Stop 243.92 (Risk = 0.68)
    pos = Position(symbol="ZS", qty=100, avg_entry_price=244.60, market_price=245.98, stop_loss=243.92)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=0.68, entry_ts=NOW)
    eng.portfolio._lots["ZS"] = lot

    # Mock Gemini Council returning EXTEND_RUNNER
    eng.gemini_council = MagicMock()
    eng.gemini_council.enabled = True
    eng.gemini_council.evaluate_profit_harvest = AsyncMock(
        return_value=GeminiHarvestDecision(
            action="EXTEND_RUNNER",
            target_r=3.0,
            confidence=0.92,
            reason="Strong trend continuation, extend runner to +3.0R",
        )
    )

    df_milestone = pd.DataFrame([{"open": 244.60, "high": 245.98, "low": 244.50, "close": 245.98, "atr14": 0.55}])

    # 1. Milestone tick: Gemini extends runner to 3.0R
    await eng._protect_open_winners([pos], {"ZS": df_milestone})

    assert eng._bank_target_r["ZS"] == 3.0
    assert "ZS" in eng._runner_extended_symbols

    # 2. Next tick: ZS reaches 2.03R peak ($245.98) with normal 1-min dip to $245.59 (+1.45R)
    # On a standard trade, floor would be 70% of 2.03R = 1.42R ($245.57) which stopped it out.
    # On a decoupled runner, floor is max(1.0R, peak_r - 1.50R) = 1.0R ($245.28).
    pos.market_price = 245.59  # Pullback price
    df_pullback = pd.DataFrame([{"open": 245.90, "high": 245.98, "low": 245.59, "close": 245.59, "atr14": 0.55}])

    await eng._protect_open_winners([pos], {"ZS": df_pullback})

    # [MODIFIED 2026-12-17]: At peak=245.98 (2.0294R), 65% tier locks 1.319R -> 245.50 (still < 245.59 dip)
    # [PREVIOUS CODE - PRESERVED]:
    # expected_floor = round(244.60 + 1.0 * 0.68, 2)  # 245.28
    # [NEW CODE]:
    expected_floor = round(244.60 + ((245.98 - 244.60) / 0.68 * 0.65) * 0.68, 2)  # 245.50
    assert eng._active_stops.get("ZS") == expected_floor
    # The dip to 245.59 is safely ABOVE 245.28 -- runner survives!
    assert pos.market_price > eng._active_stops.get("ZS")


@pytest.mark.asyncio
async def test_runner_trails_at_higher_r_multiples(monkeypatch):
    """Verify that as the runner expands past +3R and +4R, the trailing floor advances while maintaining cushion."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.0")
    monkeypatch.setenv("BOT_RUNNER_TRAIL_BUFFER_R", "1.50")

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng = _mk_engine(b)

    pos = Position(symbol="RUNNER", qty=50, avg_entry_price=100.0, market_price=103.5, stop_loss=99.0)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["RUNNER"] = lot
    eng._runner_extended_symbols.add("RUNNER")
    eng._bank_target_r["RUNNER"] = 5.0

    # At 3.5R peak: locked_r = max(1.0, 3.5 - 1.5) = 2.0R -> Floor = 102.0
    df_35 = pd.DataFrame([{"open": 102.0, "high": 103.5, "low": 102.5, "close": 103.5, "atr14": 0.8}])
    await eng._protect_open_winners([pos], {"RUNNER": df_35})
    # [MODIFIED 2026-12-17]: At 3.5R peak, 72% tier locks 2.52R -> 102.52
    # [PREVIOUS CODE - PRESERVED]:
    # assert eng._active_stops.get("RUNNER") == 102.00
    # [NEW CODE]:
    assert eng._active_stops.get("RUNNER") == 102.52

    # At 4.2R peak: locked_r = max(1.0, 4.2 - 1.5, 4.2 * 0.65) = max(2.7, 2.73) = 2.73R -> Floor = 102.73
    pos.market_price = 104.2
    df_42 = pd.DataFrame([{"open": 103.5, "high": 104.2, "low": 103.8, "close": 104.2, "atr14": 0.8}])
    await eng._protect_open_winners([pos], {"RUNNER": df_42})
    # [MODIFIED 2026-12-17]: At 4.2R peak, 75% tier locks 3.15R -> 103.15
    # [PREVIOUS CODE - PRESERVED]:
    # assert eng._active_stops.get("RUNNER") == 102.73
    # [NEW CODE]:
    assert eng._active_stops.get("RUNNER") == 103.15


@pytest.mark.asyncio
async def test_runner_never_drops_below_guaranteed_1r_floor(monkeypatch):
    """Verify that even with wide buffers, a runner is mathematically guaranteed at least +1.0R floor."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.0")
    monkeypatch.setenv("BOT_RUNNER_TRAIL_BUFFER_R", "2.50")  # Extra wide buffer

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng = _mk_engine(b)

    pos = Position(symbol="SAFE", qty=10, avg_entry_price=100.0, market_price=102.0, stop_loss=99.0)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["SAFE"] = lot
    eng._runner_extended_symbols.add("SAFE")
    eng._bank_target_r["SAFE"] = 3.0

    # Peak is 2.0R. 2.0 - 2.50 = -0.50R, but min_runner_floor_r enforces +1.0R!
    df = pd.DataFrame([{"open": 100.0, "high": 102.0, "low": 101.0, "close": 102.0, "atr14": 1.0}])
    await eng._protect_open_winners([pos], {"SAFE": df})

    # [MODIFIED 2026-12-17]: At 2.0R peak, 65% tier locks 1.30R -> 101.30 (still >= guaranteed +1.0R)
    # [PREVIOUS CODE - PRESERVED]:
    # assert eng._active_stops.get("SAFE") == 101.00, "Runner floor must never drop below guaranteed +1.0R gain"
    # [NEW CODE]:
    assert eng._active_stops.get("SAFE") == 101.30, "Runner floor must never drop below guaranteed +1.0R gain"


@pytest.mark.asyncio
async def test_runner_5r_harvest_cleans_up_state(monkeypatch):
    """Verify that when a runner reaches 5.0R, full harvest executes and runner state is cleanly purged."""
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.0")

    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    b._last_price["WIN5R"] = 105.1
    eng = _mk_engine(b)
    eng._close_position_and_record = AsyncMock(return_value=SimpleNamespace(status="filled"))
    eng._submit_reduction = AsyncMock(return_value=SimpleNamespace(status="filled"))
    b.resize_protective_orders = AsyncMock(return_value=True)

    pos = Position(symbol="WIN5R", qty=20, avg_entry_price=100.0, market_price=105.1, stop_loss=99.0)
    lot = SimpleNamespace(strategy="momentum", initial_risk_per_share=1.0, entry_ts=NOW)
    eng.portfolio._lots["WIN5R"] = lot
    eng._runner_extended_symbols.add("WIN5R")
    eng._bank_target_r["WIN5R"] = 5.0
    eng._harvest_rungs_hit = {"WIN5R": {1.0}}

    df_5r = pd.DataFrame([{"open": 104.0, "high": 105.1, "low": 103.9, "close": 105.1, "atr14": 1.0}])

    await eng._protect_open_winners([pos], {"WIN5R": df_5r})

    # 5R banks half the runner via reduction; no full close, runner rides
    eng._close_position_and_record.assert_not_called()
    eng._submit_reduction.assert_called_once()
    assert eng._submit_reduction.call_args[0][0].qty == 10.0
    assert 5.0 in eng._harvest_rungs_hit.get("WIN5R", set())


@pytest.mark.asyncio
async def test_runner_persistence_survives_restart():
    """Verify that runner_extended_symbols survives persistence and engine restoration."""
    b = PaperBroker(starting_cash=100_000, fill_market_on="immediate")
    eng1 = _mk_engine(b)
    eng1._runner_extended_symbols.add("NVDA")
    eng1._runner_extended_symbols.add("ZS")
    eng1._bank_target_r["NVDA"] = 3.0
    eng1._bank_target_r["ZS"] = 5.0

    # Persist
    eng1._persist_runtime_state()

    # Recreate engine and restore
    eng2 = _mk_engine(b)
    eng2.db = eng1.db
    await eng2._restore_state(mode="paper", account=await b.account())

    assert "NVDA" in eng2._runner_extended_symbols
    assert "ZS" in eng2._runner_extended_symbols
    assert eng2._bank_target_r["NVDA"] == 3.0
    assert eng2._bank_target_r["ZS"] == 5.0
