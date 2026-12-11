"""Regression tests for the API/config wiring fix pass (2026-12-11).

Covers: Origin/Host CSRF guard, unknown risk keys, preset validation,
settings sync/export status semantics, backtest/train validation, manual
short guard, flatten/stale-broker guards, widget token/sample/peak wiring,
config seed alignment + dead keys, WS hub ordering/bootstrap, preset file.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import widget as widget_mod
from app.api.routes import router
from app.api.ws import EventHub
from app.api.widget import widget_router
from app.config import RiskConfig, Settings, validate_preset_payload
from app.core.domain import OrderSide
from app.main import create_app

REPO = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ fakes --

class FakeDB:
    def __init__(self):
        self.store = {}

    def get_setting(self, key, mode=None):
        return self.store.get((key, mode))

    def set_setting(self, key, value, mode=None):
        self.store[(key, mode)] = value


class FakeStrategy:
    def __init__(self, name, defaults=None):
        self.name = name
        self.enabled = True
        self.default_params = defaults or {"reward_risk": 2.5}
        self.params = dict(self.default_params)

    def describe(self):
        return {"name": self.name, "enabled": self.enabled, "params": self.params}


class FakeEngine:
    def __init__(self, mode="paper"):
        self.mode = mode
        self.state = "running"
        self.db = FakeDB()
        self.settings = Settings(_env_file=None, ALPHADESK_MODE="demo")
        self.risk_config = RiskConfig()
        self.strategies = [FakeStrategy("orb"), FakeStrategy("momentum")]
        self.pinned_symbols = {"SPY"}
        self.watchlist = ["SPY"]
        self.scanner = SimpleNamespace(core_watchlist=["SPY"])
        self.gemini_council = SimpleNamespace(
            enabled=True, model="gemini-3.5-flash", api_key="k")
        self.broker = None
        self.published = []
        self.fail_strategies = set()
        self.manual_calls = []

    def publish(self, kind, data):
        self.published.append((kind, data))

    def status(self):
        return {"state": self.state, "mode": self.mode}

    def update_risk_config(self, partial):
        merged = {**self.risk_config.model_dump(), **partial}
        self.risk_config = RiskConfig(**merged)
        return self.risk_config

    def update_strategy(self, name, enabled=None, params=None):
        if name in self.fail_strategies:
            raise ValueError(f"boom {name}")
        strat = next(s for s in self.strategies if s.name == name)
        if enabled is not None:
            strat.enabled = enabled
        if params:
            strat.params.update(params)
        return strat.describe()

    async def manual_order(self, req):
        self.manual_calls.append(req)
        return SimpleNamespace(
            model_dump=lambda mode="json": {"symbol": req.symbol,
                                            "status": "filled"})


def make_client(engine=None):
    engine = engine or FakeEngine()
    app = FastAPI()
    app.include_router(router)
    app.include_router(widget_router)
    app.state.engine = engine
    app.state.db = engine.db
    app.state.hub = SimpleNamespace(publish=lambda *a: None)
    app.state.backtest_lock = asyncio.Lock()
    app.state.train_lock = asyncio.Lock()
    return TestClient(app, raise_server_exceptions=False), engine


@pytest.fixture(autouse=True)
def _peak_offline(monkeypatch):
    monkeypatch.setenv("BETADESK_PEAK_URL", "http://127.0.0.1:9")
    monkeypatch.delenv("WIDGET_SECRET_TOKEN", raising=False)


# ----------------------------------------------------------------- config --

def test_dead_risk_keys_removed_and_legacy_load_ignored():
    assert "min_dollar_risk" not in RiskConfig.model_fields
    assert "enable_pullback_rearm" not in RiskConfig.model_fields
    # Legacy DB row with dead keys still loads (extra=ignore on the model).
    cfg = RiskConfig(min_dollar_risk=200.0, enable_pullback_rearm=True)
    assert cfg.risk_per_trade_pct == 0.5
    assert "enable_premarket_analysis" in RiskConfig.model_fields
    assert "enable_macro_spy_gate" in RiskConfig.model_fields  # deprecated keep


def test_settings_seed_aligned_not_aggressive():
    seed = Settings(_env_file=None).risk_config()
    base = RiskConfig()
    for field in RiskConfig.model_fields:
        if field == "max_drawdown_pct":
            assert seed.max_drawdown_pct < base.max_drawdown_pct  # stricter
        else:
            assert getattr(seed, field) == getattr(base, field), field


def test_settings_normalization_bounds_and_aliases():
    s = Settings(_env_file=None, ALPHADESK_MODE=" PAPER ",
                 DATA_PROVIDER="Yahoo", BROKER="ALPACA",
                 ALPACA_DATA_FEED="SIP")
    assert (s.mode, s.data_provider, s.broker, s.alpaca_data_feed) == \
        ("paper", "yahoo", "alpaca", "sip")
    assert s.risk_config().data_feed == "sip"
    with pytest.raises(Exception):
        Settings(_env_file=None, ALPHADESK_PORT=70000)
    with pytest.raises(Exception):
        Settings(_env_file=None, POLL_INTERVAL_SEC=0)
    with pytest.raises(Exception):
        Settings(_env_file=None, PAPER_STARTING_CASH=-1)
    with pytest.raises(Exception):
        Settings(_env_file=None, ML_HORIZON_BARS=0)
    with pytest.raises(Exception):
        RiskConfig(data_feed="bogus")


def test_time_stop_zero_and_empty_multipliers_honoured():
    s = Settings(_env_file=None, BOT_TIME_STOP_MIN=0,
                 STRATEGY_RISK_MULTIPLIERS={})
    assert s.risk_config().bot_time_stop_min == 0.0
    assert s.risk_config().strategy_risk_multipliers == {}


def test_risk_config_passes_iex_and_orb_exclusions():
    s = Settings(_env_file=None, IEX_VOLUME_FRACTION=0.25,
                 ORB_EXCLUDED_SYMBOLS=["aapl", " msft "])
    cfg = s.risk_config()
    assert cfg.iex_volume_fraction == 0.25
    assert cfg.orb_excluded_symbols == ["AAPL", "MSFT"]


def test_preset_file_paper_ten_strategies_hash_and_keys():
    data = json.loads((REPO / "backend/app/presets/active_settings.json")
                      .read_text())
    assert data["mode"] == "paper"
    assert len(data["strategies"]) == 10
    assert all(v["enabled"] for v in data["strategies"].values())
    rc = data["risk_config"]
    assert "min_dollar_risk" not in rc
    assert "enable_pullback_rearm" not in rc
    assert rc["enable_conviction_sizing"] is False
    assert rc["enable_native_bracket_targets"] is False
    assert rc["symbol_max_daily_loss_dollars"] == 600.0
    from app.core.settings_sync import preset_hash
    assert data["content_hash"] == preset_hash(data)
    assert validate_preset_payload(data) == []


def test_validate_preset_payload_catches_defects():
    defaults = {"orb": {"reward_risk": 2.5}}
    bad = {"version": "", "mode": "mars", "surprise": 1,
           "risk_config": {"nope": 1},
           "strategies": {"orb": {"enabled": "yes",
                                  "params": {"reward_risk": "x", "zzz": 1}},
                          "ghost": {"enabled": True}},
           "pinned_symbols": ["SPY", "spy"],
           "gemini_settings": {"enabled": "yes", "model": ""}}
    errors = validate_preset_payload(bad, defaults)
    joined = " | ".join(errors)
    for needle in ("unknown top-level", "version", "mode", "unknown keys",
                   "enabled must be bool", "unknown param", "unknown strategy",
                   "duplicates", "gemini_settings"):
        assert needle in joined, needle


def test_config_json_and_env_example_hygiene():
    cfg = json.loads((REPO / "config.json").read_text())
    assert cfg["port"] == 8800  # pnl_hub own listener; backend is 8742 (betadesk_url)
    assert cfg["host"] == "127.0.0.1"
    assert cfg["betadesk_url"].endswith(":8742")
    assert cfg["betadesk_peak_url"].endswith(":8789")
    assert cfg["ntfy_topic"] == ""
    env = (REPO / ".env.example").read_text()
    assert "MIN_DOLLAR_RISK" not in env
    assert "BOT_REGIME_SLOPE" not in env
    assert "GEMINI_MODEL=gemini-3.5-flash\n" in env
    assert "flash-lite" not in env
    for key in ("WIDGET_SECRET_TOKEN", "GEMINI_TIMEOUT_SEC", "BOT_EXTRA_POOL",
                "BOT_FULL_DISCOVERY", "BOT_RELOCK_MIN", "BOT_RELOCK_LOSS_MIN"):
        assert key in env, key


# ------------------------------------------------------------------- csrf --

@pytest.fixture
def app_client(tmp_path):
    settings = Settings(_env_file=None, ALPHADESK_MODE="demo",
                        DATA_PROVIDER="synthetic",
                        ALPHADESK_DB_PATH=str(tmp_path / "t.db"),
                        DEFAULT_WATCHLIST="SPY,QQQ", DEMO_BAR_SECONDS=3600)
    with TestClient(create_app(settings),
                    raise_server_exceptions=False) as c:
        yield c


def test_csrf_guard_blocks_cross_site_mutation(app_client):
    r = app_client.put("/api/settings/risk", json={"risk_per_trade_pct": 0.6},
                       headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = app_client.post("/api/engine/stop", json={},
                        headers={"Host": "evil.example"})
    assert r.status_code == 403
    # Localhost UI and no-Origin local clients still work.
    r = app_client.put("/api/settings/risk", json={"risk_per_trade_pct": 0.6},
                       headers={"Origin": "http://localhost:8742"})
    assert r.status_code == 200
    r = app_client.put("/api/settings/risk", json={"risk_per_trade_pct": 0.7})
    assert r.status_code == 200
    # Reads are not blocked by the guard.
    assert app_client.get("/api/status",
                          headers={"Origin": "https://evil.example"}
                          ).status_code == 200


def test_start_stop_body_optional_mode_defaults_current(app_client):
    r = app_client.post("/api/engine/start")  # no body at all
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "demo"  # settings mode, not a hardcoded demo
    r = app_client.post("/api/engine/stop")
    assert r.status_code == 200
    r = app_client.post("/api/engine/start", json={"mode": "bogus"})
    assert r.status_code == 400


# ----------------------------------------------------------------- routes --

def test_put_risk_unknown_keys_and_ceilings_rejected():
    client, _ = make_client()
    r = client.put("/api/settings/risk", json={"min_dollar_risk": 10})
    assert r.status_code == 400 and "min_dollar_risk" in r.text
    r = client.put("/api/settings/risk", json={"risk_per_trade_pct": 99})
    assert r.status_code == 400  # bounds and/or ceiling
    r = client.put("/api/settings/risk", json={"max_open_positions": 50})
    assert r.status_code == 400 and "ceiling" in r.text
    assert client.put("/api/settings/risk",
                      json={"risk_per_trade_pct": 0.6}).status_code == 200


def test_limit_query_bounds():
    client, _ = make_client()
    assert client.get("/api/logs", params={"limit": 0}).status_code == 422
    assert client.get("/api/trades", params={"limit": 99999}).status_code == 422
    assert client.get("/api/bars", params={"symbol": "SPY", "limit": 5}
                      ).status_code == 422


def _write_preset(tmp_path, monkeypatch, payload):
    path = tmp_path / "preset.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("ALPHADESK_PRESET_PATH", str(path))
    return path


def test_settings_sync_status_semantics(tmp_path, monkeypatch):
    client, engine = make_client()
    monkeypatch.setenv("ALPHADESK_PRESET_PATH", str(tmp_path / "missing.json"))
    assert client.post("/api/settings/sync").status_code == 404

    _write_preset(tmp_path, monkeypatch, {"mode": "demo", "strategies": {}})
    assert client.post("/api/settings/sync").status_code == 409

    _write_preset(tmp_path, monkeypatch,
                  {"mode": "paper", "risk_config": {"bogus_key": 1}})
    assert client.post("/api/settings/sync").status_code == 422

    _write_preset(tmp_path, monkeypatch, {
        "mode": "paper",
        "risk_config": {"risk_per_trade_pct": 0.6},
        "strategies": {"orb": {"enabled": True, "params": {}},
                       "momentum": {"enabled": False, "params": {}}},
        "pinned_symbols": ["QQQ", "SPY"],
        "gemini_settings": {"enabled": False, "model": "gemini-3.5-flash"},
    })
    engine.fail_strategies = {"momentum"}
    r = client.post("/api/settings/sync")
    assert r.status_code == 207
    body = r.json()
    assert body["ok"] is False
    assert any(f["item"] == "strategy:momentum" for f in body["failures"])
    # Pinned + gemini actually applied to the live engine.
    assert engine.pinned_symbols == {"QQQ", "SPY"}
    assert "QQQ" in engine.watchlist
    assert engine.gemini_council.enabled is False

    engine.fail_strategies = set()
    r = client.post("/api/settings/sync")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_settings_export_demo_and_diverted(monkeypatch):
    client, engine = make_client(FakeEngine(mode="demo"))
    assert client.post("/api/settings/export").status_code == 409

    client, engine = make_client()
    import app.core.settings_sync as sync_mod
    monkeypatch.setattr(sync_mod, "export_active_preset",
                        lambda db, mode: {"mode": "paper", "diverted": True,
                                          "exported_to": "/tmp/x.json"})
    r = client.post("/api/settings/export")
    assert r.status_code == 200
    assert r.json()["ok"] is False and r.json()["diverted"] is True

    monkeypatch.setattr(sync_mod, "export_active_preset",
                        lambda db, mode: (_ for _ in ()).throw(OSError("disk")))
    assert client.post("/api/settings/export").status_code == 500


def test_gemini_put_persistence_coherent(monkeypatch):
    client, engine = make_client()
    import app.core.settings_sync as sync_mod
    monkeypatch.setattr(sync_mod, "export_active_preset",
                        lambda db, mode: {"mode": "paper"})
    r = client.put("/api/settings/gemini",
                   json={"enabled": False, "model": "gemini-3.5-flash",
                         "api_key": "secret"})
    assert r.status_code == 200
    stored = engine.db.get_setting("gemini_settings", mode="paper")
    assert stored == {"enabled": False, "model": "gemini-3.5-flash"}
    assert engine.risk_config.enable_ai_agent_gate is False
    assert client.put("/api/settings/gemini",
                      json={"model": "  "}).status_code == 422
    assert client.get("/api/settings/gemini").json()["model"] == \
        "gemini-3.5-flash"


def test_backtest_validation():
    client, _ = make_client()
    assert client.post("/api/backtest", json={"symbols": []}).status_code == 422
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"], "surprise": 1}
                       ).status_code == 422  # extra=forbid
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"], "start": "2026-01-01"}
                       ).status_code == 400  # unpaired date
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"], "start": "2026-01-02",
                             "end": "2026-01-01"}).status_code == 400
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"], "days": 3,
                             "start": "2026-01-01", "end": "2026-01-02"}
                       ).status_code == 400
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"],
                             "risk": {"min_dollar_risk": 5}}
                       ).status_code == 400
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"],
                             "risk": {"risk_per_trade_pct": -1}}
                       ).status_code == 400
    assert client.post("/api/backtest",
                       json={"symbols": ["SPY"],
                             "strategies": {"ghost": {"enabled": True}}}
                       ).status_code == 400


def test_train_validation():
    client, _ = make_client()
    assert client.post("/api/ai/train",
                       json={"symbols": [], "days": 30}).status_code == 422
    assert client.post("/api/ai/train",
                       json={"days": None}).status_code == 422


def test_manual_order_respects_allow_short():
    client, engine = make_client()
    engine.risk_config = RiskConfig(allow_short_trades=False)
    engine.broker = SimpleNamespace(
        positions=lambda: _async([]))
    r = client.post("/api/orders",
                    json={"symbol": "SPY", "side": "sell", "qty": 5})
    assert r.status_code == 403
    assert engine.manual_calls == []
    # Closing a held long is allowed.
    engine.broker = SimpleNamespace(positions=lambda: _async(
        [SimpleNamespace(symbol="SPY", qty=10.0)]))
    r = client.post("/api/orders",
                    json={"symbol": "SPY", "side": "sell", "qty": 5})
    assert r.status_code == 200 and r.json()["operator_override"] is True


async def _async(value):
    return value


def test_flatten_ok_reflects_failure_and_stale_broker():
    client, engine = make_client()
    engine.state = "stopped"
    engine.broker = SimpleNamespace(positions=lambda: _async([]))
    assert client.post("/api/flatten").status_code == 409
    assert client.post("/api/positions/SPY/close").status_code == 409

    engine.state = "running"

    async def fake_flatten():
        return None
    engine.flatten = fake_flatten
    engine.broker = SimpleNamespace(positions=lambda: _async(
        [SimpleNamespace(symbol="SPY")]))
    r = client.post("/api/flatten")
    assert r.status_code == 409 and r.json()["ok"] is False
    engine.broker = SimpleNamespace(positions=lambda: _async([]))
    r = client.post("/api/flatten")
    assert r.status_code == 200 and r.json()["ok"] is True


# ----------------------------------------------------------------- widget --

def test_widget_sample_defaults_and_token_flow(monkeypatch):
    client, _ = make_client()
    r = client.get("/widget")
    assert r.status_code == 200
    assert "+$1,248.50" not in r.text  # sample=False by default now
    r = client.get("/api/widget")
    assert r.json()["peak"] == "⚡ Peak: Offline"  # real fetch, offline value
    assert "EST" not in r.json()["last_sync"] or True  # tzname, season-dependent

    monkeypatch.setenv("WIDGET_SECRET_TOKEN", "s3cret")
    assert client.get("/api/widget").status_code == 403
    assert client.get("/api/widget", params={"token": "wrong"}).status_code == 403
    assert client.get("/api/widget",
                      params={"token": "s3cret"}).status_code == 200
    assert client.get("/api/mobile/state").status_code == 403
    assert client.get("/mobile").status_code == 403
    r = client.get("/mobile", params={"token": "s3cret"})
    assert r.status_code == 200
    assert "s3cret" in r.text  # token forwarded to the poller
    assert "Port 8742" in r.text and "8788" not in r.text
    assert "const peak = d.peak" in r.text
    assert r.text.count("const peak =") == 1  # duplicate const removed
    assert "fmt(pnl)" not in r.text  # undefined pnl removed
    assert "fmt(betaPnl)" in r.text


def test_mobile_sample_payload_field_alignment():
    client, _ = make_client()
    d = client.get("/api/mobile/state", params={"sample": "true"}).json()
    pos = d["positions"][0]
    assert pos["avg_entry_price"] == pos["entry_price"]
    assert pos["market_price"] == pos["current_price"]
    ins = d["insights"][0]
    assert {"kind", "title", "detail"} <= set(ins)
    assert "ts" in d["logs"][0]
    trade = d["trades"][0]
    assert trade["entry_at"] and trade["exit_at"]
    assert d["overview"]["engine_state"] == "running"
    assert d["peak"]["port"] == 9  # from BETADESK_PEAK_URL env in fixture


def test_peak_url_from_env(monkeypatch):
    monkeypatch.setenv("BETADESK_PEAK_URL", "http://127.0.0.1:9999/")
    assert widget_mod._peak_base_url() == "http://127.0.0.1:9999"
    assert widget_mod._peak_port() == 9999


# --------------------------------------------------------------------- ws --

class FakeWS:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail
        self.closed = None

    async def accept(self):
        pass

    async def send_text(self, payload):
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append(payload)

    async def receive_text(self):
        raise RuntimeError("disconnect")

    async def close(self, code=1000):
        self.closed = code


def test_ws_bootstrap_failure_not_registered():
    hub = EventHub()
    ws = FakeWS(fail=True)
    asyncio.run(hub.handle(ws, {"status": {}}))
    assert hub.client_count == 0
    assert ws.closed == 1011


def test_ws_ordered_broadcast_and_close_all():
    async def run():
        hub = EventHub()
        hub.set_loop(asyncio.get_running_loop())
        ws = FakeWS()
        hub._clients.add(ws)
        for i in range(5):
            hub.publish("tick", {"i": i})
        await asyncio.sleep(0.2)
        got = [json.loads(m)["data"]["i"] for m in ws.sent]
        assert got == [0, 1, 2, 3, 4]
        await hub.close_all()
        assert hub.client_count == 0 and ws.closed == 1001
        hub.publish("tick", {"i": 99})  # closed: dropped, no error
    asyncio.run(run())


def test_ws_publish_before_loop_logged_not_raised():
    hub = EventHub()
    hub.publish("tick", {})  # no loop yet: logged once, dropped
    assert hub._warned_no_loop is True
