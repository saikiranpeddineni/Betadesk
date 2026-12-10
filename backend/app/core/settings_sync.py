"""Settings synchronization and version-controlled preset management.

Allows trading configurations (risk, strategies, pinned symbols, AI settings)
to be tracked in Git via JSON presets, ensuring multiple bot instances or
deployments remain strictly synchronized without database drift.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.logging import applog

if TYPE_CHECKING:
    from app.db.database import Database

PRESET_DIR = Path(__file__).resolve().parent.parent / "presets"
DEFAULT_PRESET_FILE = PRESET_DIR / "active_settings.json"


def get_preset_path() -> Path:
    env_override = os.environ.get("ALPHADESK_PRESET_PATH")
    if env_override:
        return Path(env_override).resolve()
    return DEFAULT_PRESET_FILE


def export_active_preset(db: Database, mode: str, path: Path | None = None) -> dict[str, Any]:
    """Export active risk, strategy, and watchlist configurations from DB to a JSON file."""
    # =============================================================================
    # [MODIFIED 2026-11-12]: Bypass Preset Export in Demo Mode (Prevent Test Preset Corruption)
    # ORIGINAL INTENT: Unconditionally exported DB configurations into active_settings.json regardless of mode.
    # REASON FOR CHANGE: Demo mode is strictly for offline unit tests and simulation. Calling
    # update_risk_config/update_strategy during unit tests overwrote the version-controlled
    # active_settings.json with empty/dummy test parameters, corrupting the repository preset.
    # SAFE ROLLBACK: Remove the mode == 'demo' guard below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # target_path = path or get_preset_path()
    # target_path.parent.mkdir(parents=True, exist_ok=True)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    if mode == "demo":
        return {}

    target_path = path or get_preset_path()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    # =============================================================================

    risk_cfg = db.get_setting("risk_config", mode=mode)
    strategies = db.get_setting("strategies", mode=mode)
    pinned = db.get_setting("pinned_symbols", mode=mode)
    gemini = db.get_setting("gemini_settings", mode=mode)

    payload = {
        "_comment": "Version-controlled preset. Keep in Git to synchronize bots.",
        "version": "1.0",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "risk_config": risk_cfg or {},
        "strategies": strategies or {},
        "pinned_symbols": pinned or [],
        "gemini_settings": gemini or {},
    }

    tmp_path = target_path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    tmp_path.replace(target_path)

    applog.info("settings_sync", f"Exported active preset to {target_path}")
    return payload


def import_active_preset(db: Database, mode: str, path: Path | None = None) -> dict[str, Any] | None:
    """Import configurations from JSON preset file into DB."""
    target_path = path or get_preset_path()
    if not target_path.exists():
        return None

    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        applog.error("settings_sync", f"Failed to read preset {target_path}: {exc}")
        return None

    # [MODIFIED 2026-12-09]: A preset exported in paper mode can contain
    # settings validated only in paper. The original import below wrote
    # directly to the requested mode. Validate before every database write;
    # older presets without mode metadata still use the requested mode.
    preset_mode = data.get("mode")
    if preset_mode is not None and preset_mode != mode:
        applog.warning("settings_sync", f"Preset for {preset_mode!r} cannot be imported into {mode!r}")
        return None

    if "risk_config" in data and data["risk_config"]:
        db.set_setting("risk_config", data["risk_config"], mode=mode)
    if "strategies" in data and data["strategies"]:
        db.set_setting("strategies", data["strategies"], mode=mode)
    if "pinned_symbols" in data and data["pinned_symbols"]:
        db.set_setting("pinned_symbols", data["pinned_symbols"], mode=mode)
    if "gemini_settings" in data and data["gemini_settings"]:
        db.set_setting("gemini_settings", data["gemini_settings"], mode=mode)

    applog.info("settings_sync", f"Imported active preset from {target_path} into mode '{mode}'")
    return data


def seed_or_sync_settings(db: Database, mode: str) -> None:
    """On engine startup, ensure database is initialized and synchronized from preset."""
    # =============================================================================
    # [MODIFIED 2026-10-22]: Bypass Preset Sync in Demo Mode (Unit Test Isolation)
    # ORIGINAL INTENT: Unconditionally synced active_settings.json into all modes including demo.
    # REASON FOR CHANGE: Demo mode is strictly for offline unit tests and deterministic simulation.
    # Overwriting test databases with paper preset configurations broke unit test isolation.
    # SAFE ROLLBACK: Remove mode == 'demo' guard below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # preset_file = get_preset_path()
    # existing_risk = db.get_setting("risk_config", mode=mode)
    # auto_sync = os.environ.get("AUTO_SYNC_SETTINGS_FROM_PRESET", "true").lower() in ("true", "1", "yes")
    # if preset_file.exists():
    #     if not existing_risk or auto_sync:
    #         import_active_preset(db, mode, preset_file)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    if mode == "demo":
        return

    preset_file = get_preset_path()
    # Check if DB already has stored risk config
    existing_risk = db.get_setting("risk_config", mode=mode)

    auto_sync = os.environ.get("AUTO_SYNC_SETTINGS_FROM_PRESET", "true").lower() in ("true", "1", "yes")

    if preset_file.exists():
        if not existing_risk or auto_sync:
            # Sync settings from git-tracked preset into database
            import_active_preset(db, mode, preset_file)
    # =============================================================================
    else:
        # First time: export whatever is in DB to create the active preset file
        if existing_risk:
            export_active_preset(db, mode, preset_file)
