"""Wiring regression tests for launchers/installers/scripts/pnl_hub.

Static assertions pin the audited fixes (port 8742, BOT_* parity, gated
dangerous pipeline, installer checks) so they cannot silently regress.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

BOT_DEFAULTS = [
    "BOT_RUNNER_LADDER", "BOT_ALL_OR_NOTHING_EXIT", "BOT_BANK_1R",
    "BOT_LADDER_ARM_R", "BOT_LADDER_BUFFER_R", "BOT_BE_ARM_R",
    "BOT_EXTRA_POOL", "BOT_RELOCK_MIN", "BOT_RELOCK_LOSS_MIN",
    "BOT_FULL_DISCOVERY", "BOT_INCUBATION_MINUTES", "BOT_TIME_STOP_MIN",
    "BOT_PROOF_R", "BOT_GREEN_FLOOR_R", "BOT_ADAPTIVE_REENTRY",
    "BOT_TRAIL_AFTER_PROOF", "AUTO_SYNC_SETTINGS_FROM_PRESET",
]
LAUNCHERS = ["start.sh", "dev.sh", "start.ps1", "dev.ps1"]


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_port_unified_8742_no_stale_ports():
    for rel in LAUNCHERS + ["install.sh", "install.ps1", "pnl_hub.py", "README.md"]:
        text = read(rel)
        assert "8788" not in text, rel
        assert "127.0.0.1:8000" not in text, rel
    assert "8742" in read("start.ps1")
    assert 'http://127.0.0.1:8742' in read("install.sh")
    assert 'http://127.0.0.1:8742' in read("install.ps1")
    # Peak stays on its own port.
    assert "8789" in read("pnl_hub.py")


def test_launcher_bot_parity_and_no_dead_flag():
    for rel in LAUNCHERS:
        text = read(rel)
        for key in BOT_DEFAULTS:
            assert key in text, f"{rel} missing {key}"
        assert "BOT_REGIME_SLOPE" not in text, rel


def test_dev_launchers_vite_port_and_reload_dir():
    assert "VITE_BACKEND_PORT=8742" in read("dev.sh")
    assert "VITE_BACKEND_PORT" in read("dev.ps1") and '"8742"' in read("dev.ps1")
    assert "--reload-dir backend" in read("dev.sh")
    assert '"--reload-dir", "backend"' in read("dev.ps1")


def test_start_sh_dist_and_port_conflict_checks():
    text = read("start.sh")
    assert "frontend/dist/index.html" in text
    assert "already in use" in text


def test_cmd_wrappers_forward_args_and_exit_code():
    for rel in ["start.cmd", "install.cmd"]:
        text = read(rel)
        assert "%*" in text and "exit /b %EXITCODE%" in text, rel


def _has_working_bash() -> bool:
    try:
        return subprocess.run(["bash", "-c", "true"], capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


# =============================================================================
# [MODIFIED 2026-12-19]: Skip POSIX bash test cleanly when no working bash exists
# ORIGINAL INTENT: Ran bash -c unconditionally; failed on stock Windows (WSL stub exit 1).
# REASON FOR CHANGE: Allow full `pytest backend/tests` to run with zero -k exclusions on Windows.
# SAFE ROLLBACK: Remove @pytest.mark.skipif decorator below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# def test_sh_env_parser_quoted_hash_and_opt_out(tmp_path):
# -----------------------------------------------------------------------------
# [NEW CODE]:
@pytest.mark.skipif(not _has_working_bash(), reason="Working bash interpreter unavailable on this host")
def test_sh_env_parser_quoted_hash_and_opt_out(tmp_path):
# =============================================================================
    (tmp_path / ".env").write_text(
        'ALPHADESK_PORT="8742" # trailing\n'
        'QUOTED_HASH="a#b c"\n'
        "SINGLE='x#y'\n"
        "UNQUOTED=val # comment\n"
        "HASHVAL=a#b\n"
        "AUTO_SYNC_SETTINGS_FROM_PRESET=false\n"
    )
    start = read("start.sh")
    fn = start[start.index("load_env_file()"):start.index("# Shared BOT_*")]
    script = fn + (
        'echo "$ALPHADESK_PORT|$QUOTED_HASH|$SINGLE|$UNQUOTED|$HASHVAL|'
        '$AUTO_SYNC_SETTINGS_FROM_PRESET"\n'
    )
    out = subprocess.run(["bash", "-c", script], cwd=tmp_path,
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "8742|a#b c|x#y|val|a#b|false"


def test_installers_python_node_npm_ci_and_prod_requirements():
    sh, ps = read("install.sh"), read("install.ps1")
    for text in (sh, ps):
        assert "3.11" in text and "3.12 preferred" in text
        assert "python3.10" not in text and '"-3.10"' not in text
        assert "npm ci" in text
        assert "requirements.txt" in text
    assert "--dev" in sh and "requirements-dev.txt" in sh
    assert "[switch]$Dev" in ps
    assert "NODE_MAJOR" in sh and "-lt 18" in sh
    assert "[int]$Matches[1] -lt 18" in ps


def test_run_and_shutdown_gated_and_safe():
    text = read("scripts/run_and_shutdown.py")
    assert "--yes-i-understand" in text
    assert "git add -u" not in text.replace("(`git add -u`)", "")
    assert "feature/2026-10-26" not in text
    out = subprocess.run([sys.executable, "scripts/run_and_shutdown.py"],
                         cwd=ROOT, capture_output=True, text=True)
    assert out.returncode == 2
    assert "Refusing to run" in out.stderr


def test_standard_backtests_costs_and_anchoring():
    text = read("scripts/run_standard_3_backtests.py")
    assert 'payload.get("slippage_bps", 5.0)' in text
    assert 'payload.get("commission_per_share", 0.0035)' in text
    assert "Path(__file__)" in text and "mkdir(parents=True" in text
    assert "not found in" in text  # clear missing-benchmark error
    assert "profit_factor'] is not None" in text


def test_verify_scripts_anchored_and_no_daily_halted():
    for rel in ["scripts/verify-ui-fixes.mjs", "scripts/verify-pin-ui.mjs",
                "scripts/verify-trades-paging.mjs", "scripts/verify-new-ui-features.mjs"]:
        text = read(rel)
        assert "import.meta.url" in text and "process.cwd()" not in text, rel
    ui = read("scripts/verify-ui-fixes.mjs")
    assert 'includes("dailyHalted")' not in ui
    assert "cooldownUntil" in ui


def test_requirements_pytz_and_upper_bounds():
    text = read("requirements.txt")
    assert "pytz" in text
    for line in text.splitlines():
        if line and not line.startswith("#"):
            assert "<" in line or line.startswith("pytz"), line


def test_pytest_slow_marker_and_gitignore():
    ini = read("pytest.ini")
    assert "slow:" in ini and 'not slow' in ini
    assert "ignore::DeprecationWarning\n" not in ini  # narrowed filters
    gi = read(".gitignore")
    for pat in [".env.*", "!.env.example", "tmp/", ".coverage", "*.tsbuildinfo", "*.pkl"]:
        assert pat in gi, pat
    assert '"tests"' in read("ruff.toml")


def test_nov5_scripts_field_names_and_bounds():
    audit = read("scripts/audit_nov5_trades.py")
    for field in ['payload.get("qty")', 'payload.get("entry_at")',
                  'payload.get("exit_at")', 'payload.get("initial_risk_per_share")']:
        assert field in audit, field
    assert "mode = 'paper'" in audit and "< '2026-11-06'" in audit
    bars = read("scripts/inspect_nov5_bars.py")
    assert 'unit="s"' in bars and "unit='ms'" not in bars and 'unit="ms"' not in bars
    for rel in ["scripts/inspect_nov5_orders.py", "scripts/inspect_trade_payloads.py",
                "scripts/inspect_nov5_pnl_giveback.py"]:
        assert "2026-11-06" in read(rel), rel


def _load_pnl_hub():
    spec = importlib.util.spec_from_file_location("pnl_hub_wiring", ROOT / "pnl_hub.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pnl_hub_defaults_routes_and_fields():
    hub = _load_pnl_hub()
    assert hub.DEFAULT_CONFIG["betadesk_url"] == "http://127.0.0.1:8742"
    assert hub.DEFAULT_CONFIG["betadesk_peak_url"] == "http://127.0.0.1:8789"
    assert hub.DEFAULT_CONFIG["host"] == "127.0.0.1"
    paths = {r.path for r in hub.app.routes}
    assert "/api/test-tile" in paths and "/api/force-update" in paths
    text = read("pnl_hub.py")
    assert "avg_entry_price" in text
    assert "192.168." not in text
    assert "allow_origins=[\"*\"]" not in text
    assert "@app.on_event" not in text
    assert "sample: bool = False" in text
    assert "NYSE_EARLY_CLOSES" in text and "2027-11-25" in text


def test_pnl_hub_day_pnl_not_lifetime():
    import asyncio

    hub = _load_pnl_hub()

    class Resp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

    class FakeClient:
        async def get(self, url, timeout=None):
            if "metrics" in url:
                return Resp({"stats": {"day_realized_pnl": 0.0, "realized_pnl": 9999.0,
                                       "win_rate": 50, "total_trades": 3}})
            return Resp([])

    res = asyncio.run(hub.aggregator.fetch_bot(FakeClient(), "http://x"))
    assert res["realized_pnl"] == 0.0  # day value, not lifetime fallthrough
    assert res["lifetime_realized_pnl"] == 9999.0
    assert res["realized_pnl_scope"] == "day"
    assert res["day_pnl"] == 0.0


def test_pnl_hub_token_required_beyond_loopback(monkeypatch):
    from fastapi import HTTPException

    hub = _load_pnl_hub()
    monkeypatch.delenv("PNL_HUB_TOKEN", raising=False)
    monkeypatch.setitem(hub.CONFIG, "host", "0.0.0.0")

    class Req:
        headers: dict = {}
        query_params: dict = {}

    try:
        hub._require_token(Req())
        raise AssertionError("expected fail-closed 403")
    except HTTPException as exc:
        assert exc.status_code == 403
    monkeypatch.setenv("PNL_HUB_TOKEN", "sekret")
    try:
        hub._require_token(Req())
        raise AssertionError("expected 401")
    except HTTPException as exc:
        assert exc.status_code == 401
    assert os.environ["PNL_HUB_TOKEN"] == "sekret"
