"""2026-12-11 live-paper failure mechanisms.

New bot ~85 legs net ~-$800 vs old ORB bot ~46 legs ~+$900 same day.
Dominant exit was "VWAP telemetry unknown" 5-6m cuts: poll() returns
raw fresh bars with no indicator columns, the time-stop arbiter passed
that raw frame, VWAP was always None, and the deterministic arbiter
confirmed the cut on missing telemetry. Plus 5m incubation preset,
flat burst derisk, qty 1-8 churn legs, disabled max_stop_pct.
"""
import asyncio
import json
from pathlib import Path

import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil
from app.core.domain import Position
from app.core.engine import TradingEngine, burst_derisk
from app.risk.sector_map import get_sector_etf


def _council():
    return GeminiAgentCouncil(api_key="", enabled=False)


def _raw_bars(close=99.0):
    # Raw poll frame: OHLCV only, no vwap/atr14 columns.
    return pd.DataFrame(
        {"open": [100.0], "high": [100.5], "low": [98.5],
         "close": [close], "volume": [10000.0]})


def test_missing_vwap_telemetry_holds_under_stop():
    pos = Position(symbol="MU", qty=6, avg_entry_price=100.0,
                   market_price=99.0, stop_loss=95.0)
    dec = _council()._deterministic_evaluate_exit(
        pos, _raw_bars(), 6.0, -0.2, 0.1,
        "Time-based thesis review (6m elapsed, peak 0.10R)")
    assert dec.should_exit is False
    assert "holding under protective stop" in dec.reason


def test_missing_vwap_but_stop_breached_exits():
    pos = Position(symbol="MU", qty=6, avg_entry_price=100.0,
                   market_price=94.0, stop_loss=95.0)
    dec = _council()._deterministic_evaluate_exit(
        pos, _raw_bars(94.0), 6.0, -1.2, 0.0, "thesis review")
    assert dec.should_exit is True


def test_no_bars_holds():
    pos = Position(symbol="MU", qty=6, avg_entry_price=100.0,
                   market_price=99.0, stop_loss=95.0)
    dec = _council()._deterministic_evaluate_exit(
        pos, pd.DataFrame(), 6.0, -0.2, 0.1, "thesis review")
    assert dec.should_exit is False


def test_gemini_exit_timeout_holds():
    eng = TradingEngine.__new__(TradingEngine)
    eng._gemini_budget_sec = 0.01
    eng.gemini_council = None

    async def slow():
        await asyncio.sleep(1.0)

    dec = asyncio.run(eng._gemini_timed(slow(), label="exit"))
    assert dec.should_exit is False
    assert "holding under protective stop" in dec.reason


def test_burst_derisk_graduated():
    assert burst_derisk(0, 2) == 1.0
    assert burst_derisk(1, 2) == 1.0
    assert burst_derisk(2, 2) == pytest.approx(0.75)
    assert burst_derisk(4, 2) == pytest.approx(0.75 ** 3)
    assert burst_derisk(8, 2) == 0.30  # floor, never halt


def test_crypto_miners_mapped_to_cluster():
    for sym in ("CORZ", "HUT", "WULF", "IREN", "CIFR", "RIOT"):
        assert get_sector_etf(sym) == "XLF", sym


def test_preset_incubation_and_stop_cap():
    preset = json.loads(
        (Path(__file__).parents[1] / "app/presets/active_settings.json")
        .read_text())
    assert preset["mode"] == "paper"
    assert preset["risk_config"]["bot_incubation_minutes"] >= 15.0
    assert preset["risk_config"]["max_stop_pct"] == 2.5
    assert sum(1 for v in preset["strategies"].values()
               if v.get("enabled")) == 10
