"""Regression tests for Sai's 2026-12-11 live startup log issues.

1. TXSE assets broke alpaca-py's Asset enum -> whole metadata load failed.
2. Screener called /v2/v1beta1/... -> 404 endpoint not found.
3. "Live movers (size-filters exempt)" label claimed an exemption that
   no longer exists.
"""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.scanner import MarketScanner


def _bare_scanner() -> MarketScanner:
    scanner = object.__new__(MarketScanner)
    scanner._universe_cache = None
    scanner._tclient = MagicMock()
    scanner.asset_metadata = {}
    return scanner


@pytest.mark.asyncio
async def test_txse_and_unknown_exchange_assets_do_not_break_metadata_load():
    scanner = _bare_scanner()
    # Raw /assets JSON as Alpaca returns it, incl. TXSE + a future
    # unknown exchange + a non-shortable name.
    scanner._tclient.get.return_value = [
        {"symbol": "AAPL", "exchange": "NASDAQ", "tradable": True,
         "shortable": True, "easy_to_borrow": True},
        {"symbol": "TXCO", "exchange": "TXSE", "tradable": True,
         "shortable": False, "easy_to_borrow": False},
        {"symbol": "FUTR", "exchange": "ZZZZ", "tradable": True,
         "shortable": True, "easy_to_borrow": False},
        {"symbol": "OTCX", "exchange": "OTC", "tradable": True,
         "shortable": False, "easy_to_borrow": False},
        {"symbol": "DEAD", "exchange": "NYSE", "tradable": False,
         "shortable": False, "easy_to_borrow": False},
    ]
    symbols = await scanner._all_tradable_symbols()
    # TXSE is a real exchange: admitted. Unknown/OTC: not in universe.
    assert symbols == ["AAPL", "TXCO"]
    # Metadata survives for every tradable clean symbol, incl. unknown
    # exchange, so the shortability guard keeps working.
    assert scanner.asset_metadata["AAPL"]["shortable"] is True
    assert scanner.asset_metadata["TXCO"]["shortable"] is False
    assert scanner.asset_metadata["FUTR"]["shortable"] is True
    assert "DEAD" not in scanner.asset_metadata
    # Raw endpoint used, SDK enum-validated path not needed.
    scanner._tclient.get.assert_called_once()
    scanner._tclient.get_all_assets.assert_not_called()


@pytest.mark.asyncio
async def test_asset_load_falls_back_to_sdk_objects_when_raw_unavailable():
    scanner = _bare_scanner()
    scanner._tclient.get.side_effect = RuntimeError("no raw get")

    class DummyAsset:
        def __init__(self, symbol, exchange, shortable=True):
            self.symbol = symbol
            self.exchange = exchange
            self.tradable = True
            self.shortable = shortable
            self.easy_to_borrow = shortable

    scanner._tclient.get_all_assets.return_value = [
        DummyAsset("AAPL", "NASDAQ"),
        DummyAsset("TXCO", "TXSE", shortable=False),
    ]
    symbols = await scanner._all_tradable_symbols()
    assert symbols == ["AAPL", "TXCO"]
    assert scanner.asset_metadata["TXCO"]["shortable"] is False


@pytest.mark.asyncio
async def test_screener_uses_v1beta1_version_override_and_top_only():
    scanner = object.__new__(MarketScanner)
    scanner.use_screener = True
    scanner.risk_config = None
    scanner._screener_cache = None
    scanner._screener_cache_time = None
    scanner._screener_unavailable_logged = False
    client = MagicMock()
    client.get.return_value = {
        "gainers": [{"symbol": "NVDA", "price": 140.0,
                     "percent_change": 5.0}],
        "losers": [{"symbol": "INTC", "price": 20.0,
                    "percent_change": -4.0}],
    }
    scanner.data = MagicMock()
    scanner.data.provider._client = client
    scanner._full_discovery_movers = AsyncMock(return_value=[])

    movers = await scanner._fetch_alpaca_movers(datetime.now(UTC))
    assert {m["symbol"] for m in movers} == {"NVDA", "INTC"}
    # Path must NOT embed the version (client base is v2 -> /v2/v1beta1
    # 404s); version goes through the api_version override, params top-only.
    client.get.assert_called_once_with(
        "/screener/stocks/movers", {"top": 20}, api_version="v1beta1")


@pytest.mark.asyncio
async def test_screener_failure_falls_back_and_logs_once(monkeypatch):
    scanner = object.__new__(MarketScanner)
    scanner.use_screener = True
    scanner.risk_config = None
    scanner._screener_cache = None
    scanner._screener_cache_time = None
    scanner._screener_unavailable_logged = False
    client = MagicMock()
    client.get.side_effect = RuntimeError('{"message": "endpoint not found."}')
    scanner.data = MagicMock()
    scanner.data.provider._client = client
    scanner._full_discovery_movers = AsyncMock(return_value=[])
    scanner._snapshot_fallback_movers = AsyncMock(return_value=[])

    from app.core import scanner as scanner_mod
    infos: list[str] = []
    monkeypatch.setattr(
        scanner_mod.applog, "info",
        lambda _tag, msg: infos.append(msg))
    monkeypatch.setattr(scanner_mod.applog, "debug", lambda *_a: None)

    assert await scanner._fetch_alpaca_movers(datetime.now(UTC)) == []
    assert await scanner._fetch_alpaca_movers(datetime.now(UTC)) == []
    unavailable = [m for m in infos if "Screener unavailable" in m]
    assert len(unavailable) == 1  # info once, then debug only


def test_no_size_filter_exemption_label_or_code():
    import inspect

    from app.core import engine as engine_mod
    from app.risk import manager as manager_mod

    engine_src = inspect.getsource(engine_mod)
    manager_src = inspect.getsource(manager_mod)
    assert "size-filters exempt" not in engine_src
    assert "no size-filter exemption" in engine_src
    # Movers face the same floors: no relaxed-floor branch keyed on
    # live_mover_symbols in the entry path (commented-out preserved
    # code doesn't count).
    live_lines = [ln for ln in manager_src.splitlines()
                  if not ln.strip().startswith("#")]
    assert not any("is_mover" in ln for ln in live_lines)
