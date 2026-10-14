"""API smoke tests over the full app (demo mode, temp storage)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        ALPHADESK_MODE="demo",
        DATA_PROVIDER="synthetic",
        ALPHADESK_DB_PATH=str(tmp_path / "test.db"),
        DEFAULT_WATCHLIST="SPY,QQQ",
        DEMO_BAR_SECONDS=3600,  # engine loop effectively idle during tests
        ENABLE_AI_AGENT_GATE=True,
    )
    app = create_app(settings)
    with TestClient(app) as c:
        yield c


def test_status(client):
    r = client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "stopped"
    assert body["mode"] == "demo"
    assert body["provider"] == "synthetic"
    assert "SPY" in body["watchlist"]
    assert "gemini" in body
    assert body["gemini"]["enabled"] is True
    assert "model" in body["gemini"]
    assert "mode" in body["gemini"]


def test_watchlist_roundtrip(client):
    r = client.put("/api/watchlist", json={"symbols": ["nvda", "SPY", "spy"]})
    assert r.status_code == 200
    assert r.json()["symbols"] == ["NVDA", "SPY"]
    assert client.get("/api/watchlist").json()["symbols"] == ["NVDA", "SPY"]
    assert client.put("/api/watchlist", json={"symbols": []}).status_code == 400

    # Ensure watchlist is not capped at 30 symbols
    large_list = [f"SYM{i:02d}" for i in range(35)]
    r_large = client.put("/api/watchlist", json={"symbols": large_list})
    assert r_large.status_code == 200
    assert len(r_large.json()["symbols"]) == 35
    assert len(client.get("/api/watchlist").json()["symbols"]) == 35


def test_watchlist_pin_and_purge(client):
    # Set starting watchlist with unpinned dynamic symbols
    client.put("/api/watchlist", json={"symbols": ["UNPIN1", "UNPIN2", "TSLA"]})

    # Pin TSLA
    r_pin = client.post("/api/watchlist/pin", json={"symbol": "TSLA", "pinned": True})
    assert r_pin.status_code == 200
    assert r_pin.json()["pinned"] is True
    assert "TSLA" in r_pin.json()["pinned_symbols"]

    # Check GET /api/watchlist includes pinned_symbols
    get_res = client.get("/api/watchlist").json()
    assert "TSLA" in get_res["pinned_symbols"]

    # Purge unpinned: UNPIN1 and UNPIN2 should be purged, TSLA retained
    r_purge = client.post("/api/watchlist/purge")
    assert r_purge.status_code == 200
    remaining = r_purge.json()["remaining"]
    assert "TSLA" in remaining
    assert "UNPIN1" not in remaining
    assert "UNPIN2" not in remaining


def test_bars_endpoint(client):
    r = client.get("/api/bars", params={"symbol": "SPY", "limit": 50})
    assert r.status_code == 200
    body = r.json()
    assert body["symbol"] == "SPY"
    assert len(body["bars"]) > 0
    bar = body["bars"][-1]
    for key in ("t", "o", "h", "l", "c", "v"):
        assert key in bar


def test_engine_start_stop_demo(client):
    r = client.post("/api/engine/start", json={"mode": "demo"})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "running"
    # Double start is a clean 400
    assert client.post("/api/engine/start", json={"mode": "demo"}).status_code == 400

    positions = client.get("/api/positions")
    assert positions.status_code == 200

    order = client.post("/api/orders", json={"symbol": "SPY", "side": "buy", "qty": 5})
    assert order.status_code == 200, order.text
    assert order.json()["status"] == "filled"
    positions = client.get("/api/positions").json()
    assert any(p["symbol"] == "SPY" for p in positions)

    closed = client.post("/api/positions/SPY/close")
    assert closed.status_code == 200

    r = client.post("/api/engine/stop", json={})
    assert r.status_code == 200
    assert r.json()["state"] == "stopped"


def test_live_mode_is_gated(client):
    r = client.post("/api/engine/start", json={"mode": "live", "confirm": "LIVE"})
    assert r.status_code == 403
    assert "disabled" in r.json()["detail"].lower()


def test_risk_settings_validation(client):
    r = client.put("/api/settings/risk", json={"risk_per_trade_pct": 0.75})
    assert r.status_code == 200
    assert r.json()["risk_per_trade_pct"] == 0.75
    assert client.get("/api/settings").json()["risk"]["risk_per_trade_pct"] == 0.75
    # Out-of-bounds rejected by validation
    assert client.put("/api/settings/risk", json={"risk_per_trade_pct": -1}).status_code == 400


def test_gemini_settings_api(client):
    r = client.get("/api/settings/gemini")
    assert r.status_code == 200
    data = r.json()
    assert "enabled" in data
    assert "model" in data
    assert "mode" in data

    # Update Gemini settings via PUT
    put_r = client.put("/api/settings/gemini", json={"enabled": False, "model": "gemini-1.5-pro"})
    assert put_r.status_code == 200
    assert put_r.json()["enabled"] is False
    assert put_r.json()["model"] == "gemini-1.5-pro"

    # Status reflects update
    status_r = client.get("/api/status")
    assert status_r.json()["gemini"]["enabled"] is False
    assert status_r.json()["gemini"]["model"] == "gemini-1.5-pro"


def test_strategies_endpoints(client):
    r = client.get("/api/strategies")
    assert r.status_code == 200
    names = {s["name"] for s in r.json()}
    assert {"orb", "momentum", "vwap_reversion", "rsi2_reversion"} <= names
    r = client.put("/api/strategies/orb", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert client.put("/api/strategies/nope", json={"enabled": True}).status_code == 404


def test_backtest_endpoint(client):
    r = client.post("/api/backtest", json={"symbols": ["SPY"], "days": 3})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "metrics" in body and "equity_curve" in body
    runs = client.get("/api/backtests").json()
    assert len(runs) == 1
    full = client.get(f"/api/backtests/{body['id']}")
    assert full.status_code == 200
    assert full.json()["id"] == body["id"]


def test_logs_insights_metrics(client):
    assert client.get("/api/logs").status_code == 200
    assert client.get("/api/insights").status_code == 200
    assert client.get("/api/metrics").status_code == 200
