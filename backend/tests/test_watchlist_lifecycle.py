"""Watchlist lifecycle integration tests: pinned anchors, dynamic movers, and rollover pruning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import pytest

from app.config import Settings
from app.core.clock import ET
from app.core.engine import TradingEngine
from app.db.database import Database


@pytest.fixture
async def engine(tmp_path):
    settings = Settings(
        ALPHADESK_MODE="demo",
        DATA_PROVIDER="synthetic",
        ALPHADESK_DB_PATH=str(tmp_path / "watchlist_test.db"),
        DEFAULT_WATCHLIST="SPY,NVDA",
        DEMO_BAR_SECONDS=3600,
    )
    db = Database(settings.resolved_db_path)
    eng = TradingEngine(settings, db)
    yield eng
    await eng.shutdown()


@pytest.mark.asyncio
async def test_pinned_symbols_persistence(engine: TradingEngine, tmp_path):
    # Initial pinned anchors default to settings (plus default extra anchors)
    assert "SPY" in engine.pinned_symbols
    assert "NVDA" in engine.pinned_symbols

    # Pin a new symbol
    res = await engine.toggle_pin("LUNR", True)
    assert res["pinned"] is True
    assert "LUNR" in engine.pinned_symbols
    assert "LUNR" in engine.watchlist

    # Unpin SPY
    res_unpin = await engine.toggle_pin("SPY", False)
    assert res_unpin["pinned"] is False
    assert "SPY" not in engine.pinned_symbols

    # Verify a new engine instance reloads the persisted pinned symbols
    db = Database(engine.settings.resolved_db_path)
    new_eng = TradingEngine(engine.settings, db)
    assert "LUNR" in new_eng.pinned_symbols
    assert "SPY" not in new_eng.pinned_symbols
    await new_eng.shutdown()


@pytest.mark.asyncio
async def test_purge_unpinned_preserves_pinned_and_positions(engine: TradingEngine):
    await engine.ensure_data()
    engine.pinned_symbols = {"SPY", "NVDA"}
    engine.watchlist = ["SPY", "NVDA", "TRANSIENT_A", "TRANSIENT_B"]

    # Trigger manual purge of unpinned tickers
    purged = await engine.purge_unpinned()
    assert set(purged) == {"TRANSIENT_A", "TRANSIENT_B"}
    assert set(engine.watchlist) == {"SPY", "NVDA"}
    assert engine._session_movers == set()


@pytest.mark.asyncio
async def test_session_rollover_auto_purge(engine: TradingEngine):
    await engine.ensure_data()
    engine.pinned_symbols = {"SPY", "NVDA"}
    engine.watchlist = ["SPY", "NVDA", "YESTERDAY_MOVER"]
    engine._session_movers = {"YESTERDAY_MOVER"}

    # Set last session date to yesterday
    yesterday = (datetime.now(ET) - timedelta(days=1)).strftime("%Y-%m-%d")
    engine._last_session_date = yesterday

    # Today's tick / check
    today_dt = datetime.now(UTC)
    await engine._check_session_rollover_and_prune(today_dt)

    # Yesterday's unpinned mover should be automatically purged
    assert "YESTERDAY_MOVER" not in engine.watchlist
    assert set(engine.watchlist) == {"NVDA", "SPY"}
    assert engine._session_movers == set()
    assert engine._last_session_date == today_dt.astimezone(ET).strftime("%Y-%m-%d")
