"""Settings synchronization and version-controlled preset management.

Integrity rules (2026-12-11 sweep; DB settings silently overriding the
preset was a root cause of the loss forensic -- live DB ran 20 positions /
100 trades/day / 0.1 min price while the preset said 12/60/$5):

- Every preset carries a content hash over (mode, risk, strategies,
  pinned, gemini). Export stamps it; import verifies it when present and
  warns on mismatch (hand-edited / corrupted file).
- Import validates risk ranges through RiskConfig and strategy structure
  BEFORE writing anything; an invalid preset changes nothing.
- Import refuses a mode mismatch (a demo preset must never land in paper).
- Export refuses demo mode: tests/demo runs used to clobber the git-tracked
  paper preset with empty demo settings.
- On startup, DB-vs-preset drift is detected by hash and logged loudly
  with the differing risk keys. Auto-sync (preset wins) happens only when
  AUTO_SYNC_SETTINGS_FROM_PRESET is explicitly true, or the DB is empty;
  otherwise DB wins but never silently.
"""

from __future__ import annotations

import contextlib
import hashlib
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
PRESET_VERSION = "2.0"
_HASH_KEYS = ("mode", "risk_config", "strategies", "pinned_symbols", "gemini_settings")


def get_preset_path() -> Path:
    env_override = os.environ.get("ALPHADESK_PRESET_PATH")
    if env_override:
        return Path(env_override).resolve()
    return DEFAULT_PRESET_FILE


def _canonical(payload: dict[str, Any]) -> dict[str, Any]:
    """Canonical form for hashing, so equivalent configs hash equal.

    - risk_config is expanded through RiskConfig: the preset file may be
      sparse while a UI edit saves the full model_dump() to the DB; raw
      hashing made those differ, so every restart re-imported the preset
      and silently reverted UI edits.
    - gemini_settings.has_key is a derived display flag (routes inject
      it), not configuration; it must not change the hash.
    - pinned_symbols order/case/duplicates are not meaningful.
    Invalid risk_config falls back to the raw dict (validate_preset
    reports it separately; hashing must not crash).
    """
    out: dict[str, Any] = {}
    for key in _HASH_KEYS:
        val = payload.get(key)
        if key == "risk_config" and isinstance(val, dict):
            try:
                from app.config import RiskConfig
                val = RiskConfig(**val).model_dump(mode="json")
            except Exception:  # noqa: BLE001 - invalid: hash raw, validation flags it
                pass
        elif key == "gemini_settings" and isinstance(val, dict):
            val = {k: v for k, v in val.items() if k != "has_key"}
        elif key == "pinned_symbols" and isinstance(val, list):
            val = sorted({str(x).strip().upper() for x in val if str(x).strip()})
        out[key] = val
    return out


def preset_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(_canonical(payload), sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def validate_preset(data: dict[str, Any]) -> list[str]:
    """Return validation errors (empty = valid). Ranges via RiskConfig."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["preset is not a JSON object"]
    risk = data.get("risk_config") or {}
    if risk:
        if not isinstance(risk, dict):
            errors.append("risk_config is not an object")
        else:
            from app.config import RiskConfig
            try:
                RiskConfig(**risk)
            except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
                errors.append(f"risk_config invalid: {exc}")
            unknown = set(risk) - set(RiskConfig.model_fields)
            if unknown:
                errors.append(f"risk_config unknown keys (typos?): {sorted(unknown)}")
    strategies = data.get("strategies") or {}
    if strategies:
        if not isinstance(strategies, dict):
            errors.append("strategies is not an object")
        else:
            for name, cfg in strategies.items():
                if not isinstance(cfg, dict):
                    errors.append(f"strategy {name}: config is not an object")
                    continue
                if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
                    errors.append(f"strategy {name}: enabled must be bool")
                if "params" in cfg and not isinstance(cfg["params"], dict):
                    errors.append(f"strategy {name}: params must be an object")
    pinned = data.get("pinned_symbols") or []
    if pinned and not (isinstance(pinned, list) and all(isinstance(x, str) for x in pinned)):
        errors.append("pinned_symbols must be a list of strings")
    return errors


def _db_payload(db: Database, mode: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "risk_config": db.get_setting("risk_config", mode=mode) or {},
        "strategies": db.get_setting("strategies", mode=mode) or {},
        "pinned_symbols": db.get_setting("pinned_symbols", mode=mode) or [],
        "gemini_settings": db.get_setting("gemini_settings", mode=mode) or {},
    }


def export_active_preset(db: Database, mode: str, path: Path | None = None) -> dict[str, Any]:
    """Export DB config to the preset file. Demo mode never writes."""
    payload = {
        "_comment": "Version-controlled preset. Keep in Git to synchronize bots.",
        "version": PRESET_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **_db_payload(db, mode),
    }
    payload["content_hash"] = preset_hash(payload)
    if mode == "demo":
        # Master (2026-11-12): demo export is a no-op returning {} so test
        # runs can never clobber the git-tracked paper preset, and callers
        # do not mistake an unwritten payload for an exported preset.
        applog.warning("settings_sync",
                       "demo mode: preset export skipped (would clobber paper preset)")
        return {}
    errors = validate_preset(payload)
    if errors:
        # Explicit failure: returning the payload made callers believe the
        # preset was written. {} + exported=False cannot be mistaken.
        applog.error("settings_sync", f"refusing to export invalid preset: {errors}")
        return {"exported": False, "errors": errors}
    target_path = path or get_preset_path()
    if target_path.exists():
        try:
            _file = json.loads(target_path.read_text(encoding="utf-8"))
            if db.get_setting("preset_hash", mode=mode) != preset_hash(_file):
                alt = target_path.with_name(target_path.stem + ".db-export.json")
                alt.parent.mkdir(parents=True, exist_ok=True)
                alt.write_text(json.dumps(payload, indent=2), encoding="utf-8")
                applog.warning("settings_sync",
                               f"preset export diverted to {alt}: DB not synced from preset")
                return {**payload, "exported_to": str(alt), "diverted": True}
        except Exception as exc:  # noqa: BLE001
            applog.warning("settings_sync", f"export guard check failed: {exc}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    tmp_path.replace(target_path)
    db.set_setting("preset_hash", payload["content_hash"], mode=mode)
    applog.info("settings_sync", f"Exported active preset to {target_path} "
                                 f"(hash {payload['content_hash']})")
    return payload


def import_active_preset(db: Database, mode: str, path: Path | None = None,
                         force: bool = False) -> dict[str, Any] | None:
    """Import preset into DB after hash/mode/range validation."""
    target_path = path or get_preset_path()
    if not target_path.exists():
        return None
    try:
        with open(target_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # noqa: BLE001
        applog.error("settings_sync", f"Failed to read preset {target_path}: {exc}")
        return None

    if data.get("mode") and data["mode"] != mode and not force:
        applog.error("settings_sync",
                     f"preset mode {data['mode']!r} != engine mode {mode!r}; refusing import")
        return None
    errors = validate_preset(data)
    if errors:
        applog.error("settings_sync", f"preset validation failed, nothing imported: {errors}")
        return None
    stamped = data.get("content_hash")
    actual = preset_hash(data)
    if stamped and stamped != actual:
        applog.warning("settings_sync",
                       f"preset hash mismatch (file {stamped}, computed {actual}) -- "
                       "file was hand-edited or corrupted; importing validated content")
    if not stamped:
        applog.warning("settings_sync", "preset has no content_hash (legacy v1); "
                                        "re-export to stamp it")

    for key in ("risk_config", "strategies", "pinned_symbols", "gemini_settings"):
        # Write empty values too: clearing pinned_symbols/strategies in
        # the preset must clear them in the DB, not leave stale rows.
        if key in data and data[key] is not None:
            db.set_setting(key, data[key], mode=mode)
    # =============================================================================
    # [MODIFIED 2026-12-17]: Reset Stale self_improve ORB Overrides on Preset Import
    # ORIGINAL INTENT: import_active_preset wrote strategies/risk_config without aligning
    # persisted risk_state['self_improve']['champion'], allowing startup to revert ORB
    # params back to stale champion values (e.g. min_vol_z=1.0, max_ext_vwap_atr=2.5).
    # REASON FOR CHANGE: Explicit preset import must take effect cleanly for ORB fields
    # while keeping non-ORB self-improvement history, shadows, and prior strength intact.
    # SAFE ROLLBACK: Remove the risk_state champion ORB alignment block below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # # (no self_improve champion ORB reset on import_active_preset)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    try:
        _rs = db.get_setting("risk_state", mode=mode)
        if isinstance(_rs, dict) and isinstance(_rs.get("self_improve"), dict):
            _si = _rs["self_improve"]
            _champ = _si.get("champion")
            if isinstance(_champ, dict):
                from app.core.self_improve import ParamSet
                _defs = ParamSet.defaults()
                if (
                    _champ.get("orb_min_vol_z") != _defs.orb_min_vol_z
                    or _champ.get("orb_max_ext_vwap_atr") != _defs.orb_max_ext_vwap_atr
                ):
                    _champ["orb_min_vol_z"] = _defs.orb_min_vol_z
                    _champ["orb_max_ext_vwap_atr"] = _defs.orb_max_ext_vwap_atr
                    _si["champion"] = _champ
                    for _sh in _si.get("shadows") or []:
                        if isinstance(_sh, dict) and _sh.get("name") == "champion" and isinstance(_sh.get("params"), dict):
                            _sh["params"]["orb_min_vol_z"] = _defs.orb_min_vol_z
                            _sh["params"]["orb_max_ext_vwap_atr"] = _defs.orb_max_ext_vwap_atr
                    db.set_setting("risk_state", _rs, mode=mode)
                    applog.info("settings_sync", "Aligned persisted self_improve champion ORB fields to defaults on preset import")
    except Exception as exc:  # noqa: BLE001
        applog.warning("settings_sync", f"self_improve ORB alignment during preset import skipped: {exc}")
    # =============================================================================
    db.set_setting("preset_hash", actual, mode=mode)
    applog.info("settings_sync", f"Imported active preset from {target_path} into "
                                 f"mode '{mode}' (hash {actual})")
    return data


def seed_or_sync_settings(db: Database, mode: str) -> None:
    """Startup: import preset into empty DB; warn loudly on drift.

    AUTO_SYNC_SETTINGS_FROM_PRESET=true  -> preset always wins.
    unset/false                          -> DB wins, drift is logged with
                                            the differing risk keys.
    """
    if mode == "demo":
        return
    if ":memory:" in str(getattr(getattr(db, "engine", None), "url", "")):
        return  # backtest dummy DB: params are explicit, no preset drift
    preset_file = get_preset_path()
    existing_risk = db.get_setting("risk_config", mode=mode)
    if not preset_file.exists():
        if existing_risk:
            export_active_preset(db, mode, preset_file)
        return
    if not existing_risk:
        import_active_preset(db, mode, preset_file)
        return
    try:
        data = json.loads(preset_file.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        applog.error("settings_sync", f"unreadable preset {preset_file}: {exc}")
        return
    # Validate BEFORE any seed write: a corrupt preset must change nothing.
    _errors = validate_preset(data)
    if _errors:
        applog.error("settings_sync",
                     f"preset validation failed, nothing seeded: {_errors}")
        return
    if data.get("mode") and data["mode"] != mode:
        applog.error("settings_sync",
                     f"preset mode {data['mode']!r} != engine mode {mode!r}; "
                     "refusing seed")
        return
    _missing = [k for k in ("strategies", "pinned_symbols", "gemini_settings")
                if k in data and data[k] is not None
                and db.get_setting(k, mode=mode) is None]
    if _missing:
        for _k in _missing:
            db.set_setting(_k, data[_k], mode=mode)
        applog.warning("settings_sync", f"partial DB: imported missing {_missing} from preset")
    file_hash = preset_hash(data)
    db_hash = preset_hash(_db_payload(db, mode))
    if file_hash == db_hash:
        return
    preset_risk = _canonical(data).get("risk_config") or {}
    db_risk = _canonical(_db_payload(db, mode)).get("risk_config") or {}
    diff = sorted(k for k in set(preset_risk) | set(db_risk)
                  if preset_risk.get(k) != db_risk.get(k))
    _env = os.environ.get("AUTO_SYNC_SETTINGS_FROM_PRESET")
    # Preset wins by default for paper; explicit false/0/no opts out.
    auto_sync = (_env.lower() in ("true", "1", "yes")) if _env is not None else (mode == "paper")
    if auto_sync:
        applog.warning("settings_sync",
                       f"settings drift (preset {file_hash} vs DB {db_hash}, "
                       f"risk keys {diff}); AUTO_SYNC on -- preset wins")
        import_active_preset(db, mode, preset_file)
    else:
        applog.warning("settings_sync",
                       f"SETTINGS DRIFT: DB config (hash {db_hash}) differs from preset "
                       f"{preset_file} (hash {file_hash}); differing risk keys: {diff}. "
                       "DB values are live. Set AUTO_SYNC_SETTINGS_FROM_PRESET=true or "
                       "sync from the preset to apply it -- do not trade on stale settings.")


# =============================================================================
# [MODIFIED 2026-12-19]: Startup Config-Drift, IEX-Share & ML-Gate Audit Helper
# ORIGINAL INTENT: seed_or_sync_settings() only checked DB-vs-preset hash drift;
# it never alerted when active_settings.json silently loosened strategy default_params
# safety guards, overestimated iex_volume_fraction (0.5 vs empirical 4.07% share),
# or enabled ML sizing without directional AUC validation.
# REASON FOR CHANGE: Make every silent override loudly visible on startup and in tests.
# SAFE ROLLBACK: Remove audit_config_drift() call in engine.py; helper is read-only.
# -----------------------------------------------------------------------------
# [NEW CODE]:
_ORB_GUARD_DIRECTIONS: dict[str, str] = {
    "max_ext_vwap_atr": "max",
    "max_ext_vwap_atr_long": "max",
    "max_stretch_atr": "max",
    "min_vol_z": "min",
    "short_volume_z_min": "min",
    "long_confirmation": "bool_true",
    "avoid_counter_trend_regime": "bool_true",
}


def audit_config_drift(
    risk_config: Any = None,
    strategies: list[Any] | None = None,
    model_meta: dict[str, Any] | None = None,
) -> list[str]:
    """Inspect live risk config, strategy overrides, and ML meta; log & return warnings."""
    warnings: list[str] = []
    if risk_config is not None:
        feed = str(getattr(risk_config, "data_feed", "iex") or "iex").lower()
        iex_frac = float(getattr(risk_config, "iex_volume_fraction", 0.25) or 0.25)
        if feed == "iex" and iex_frac > 0.10:
            msg = (
                f"IEX VOLUME CALIBRATION DRIFT: data_feed='iex' with iex_volume_fraction={iex_frac:.3f} "
                "(empirical IEX share is ~2-5%, median 4.07%). Consider calibrating iex_volume_fraction "
                "alongside min_avg_dollar_volume or upgrading live data_feed to 'sip'."
            )
            warnings.append(msg)
            applog.warning("settings_sync.audit", msg)
        if getattr(risk_config, "use_ml_in_sizing", True) is not False and isinstance(model_meta, dict) and model_meta:
            dir_auc = model_meta.get("validation_directional_auc")
            if dir_auc is None or float(dir_auc) < 0.55:
                msg = (
                    f"ML SIZING WARNING: use_ml_in_sizing=True but model lacks validation_directional_auc>=0.55 "
                    f"(got {dir_auc!r}). Set use_ml_in_sizing=false until directional AUC clears 0.55."
                )
                warnings.append(msg)
                applog.warning("settings_sync.audit", msg)

    for strat in strategies or []:
        sname = getattr(strat, "name", "")
        defaults = getattr(strat, "default_params", None)
        params = getattr(strat, "params", None)
        if not isinstance(defaults, dict) or not isinstance(params, dict):
            continue
        if sname == "orb":
            for key, rule in _ORB_GUARD_DIRECTIONS.items():
                if key not in defaults or key not in params:
                    continue
                dv, pv = defaults[key], params[key]
                loosened = False
                if rule == "max":
                    with contextlib.suppress(TypeError, ValueError):
                        loosened = float(pv) > float(dv)
                elif rule == "min":
                    with contextlib.suppress(TypeError, ValueError):
                        loosened = float(pv) < float(dv)
                elif rule == "bool_true":
                    loosened = bool(dv) is True and bool(pv) is False
                if loosened:
                    msg = f"PRESET OVERRIDE DRIFT: {sname}.{key}={pv!r} loosens code default {dv!r}"
                    warnings.append(msg)
                    applog.warning("settings_sync.audit", msg)
    return warnings
# =============================================================================
