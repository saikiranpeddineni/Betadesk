"""REST API.

Everything the dashboard does goes through these routes; the WebSocket at
/ws streams live updates. All state lives in app.state (engine, db, hub).

Auth/CSRF model (local-only API): there is no user login. Mutating routes
(POST/PUT/PATCH/DELETE) and the /ws upgrade are guarded in app.main by an
Origin/Host check -- a non-local Origin or Host is rejected with 403, which
blocks cross-site form/fetch posts and DNS-rebinding from a browser on this
machine. Requests with no Origin (curl, local scripts, the widget poller)
and the localhost dashboard UI are preserved. The widget/mobile read
endpoints keep their own optional WIDGET_SECRET_TOKEN flow. Do NOT expose
this API beyond localhost without adding real authentication.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.backtest.engine import BacktestParams, BacktestResult, run_backtest
from app.core.domain import OrderRequest, OrderSide, OrderType, utcnow
from app.core.logging import applog
from app.config import VALID_MODES, RiskConfig, risk_ceilings, validate_preset_payload

router = APIRouter(prefix="/api")


def _engine(request: Request):  # noqa: ANN202
    return request.app.state.engine


def _db(request: Request):  # noqa: ANN202
    return request.app.state.db


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _reject_unknown_risk_keys(body: dict) -> None:
    """Explicit unknown-key rejection for risk payloads.

    RiskConfig itself stays extra="ignore" so legacy DB rows (e.g. a stored
    min_dollar_risk from before its removal) still load at boot; only the
    API boundary rejects typos/dead keys instead of silently dropping them.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="risk payload must be an object")
    unknown = sorted(set(body) - set(RiskConfig.model_fields))
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown risk keys: {unknown}. "
                   f"Valid keys: {sorted(RiskConfig.model_fields)}")


def _reject_above_ceilings(body: dict) -> None:
    """Wire the (previously dead) risk_ceilings() policy into the API."""
    ceilings = risk_ceilings()
    for key, ceiling in ceilings.items():
        value = body.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and value > ceiling:
            raise HTTPException(
                status_code=400,
                detail=f"{key}={value} exceeds policy ceiling {ceiling} "
                       f"(raise RISK_CEILING_* in .env to change it)")


# ---------------------------------------------------------------- status --

@router.get("/status")
async def get_status(request: Request) -> dict:
    return _engine(request).status()


class StartBody(_StrictBody):
    # None = keep current/settings mode (never silently fall back to demo).
    mode: str | None = None
    confirm: str = ""


@router.post("/engine/start")
async def engine_start(request: Request, body: StartBody | None = None) -> dict:
    engine = _engine(request)
    body = body or StartBody()
    mode = (body.mode or getattr(engine, "mode", None)
            or engine.settings.mode).strip().lower()
    if mode not in VALID_MODES:
        raise HTTPException(status_code=400,
                            detail=f"mode must be one of {VALID_MODES}")
    try:
        await engine.start(mode, confirm=body.confirm)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return engine.status()


class StopBody(_StrictBody):
    flatten: bool | None = None


@router.post("/engine/stop")
async def engine_stop(request: Request, body: StopBody | None = None) -> dict:
    engine = _engine(request)
    await engine.stop(flatten=(body.flatten if body else None))
    return engine.status()


@router.post("/engine/reset-halt")
async def engine_reset_halt(request: Request) -> dict:
    engine = _engine(request)
    engine.reset_halt()
    return engine.status()


# ------------------------------------------------------------- watchlist --

class WatchlistBody(_StrictBody):
    symbols: list[str]


@router.get("/watchlist")
async def get_watchlist(request: Request) -> dict:
    engine = _engine(request)
    return {
        "symbols": engine.watchlist,
        "pinned_symbols": sorted(getattr(engine, "pinned_symbols", set())),
    }


@router.put("/watchlist")
async def put_watchlist(body: WatchlistBody, request: Request) -> dict:
    try:
        symbols = await _engine(request).set_watchlist(body.symbols)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"symbols": symbols}


class WatchlistPinBody(_StrictBody):
    symbol: str
    pinned: bool


@router.post("/watchlist/pin")
async def post_watchlist_pin(body: WatchlistPinBody, request: Request) -> dict:
    try:
        return await _engine(request).toggle_pin(body.symbol, body.pinned)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/watchlist/purge")
async def post_watchlist_purge(request: Request) -> dict:
    purged = await _engine(request).purge_unpinned()
    return {"purged": purged, "remaining": _engine(request).watchlist}


# ------------------------------------------------------------------ data --

@router.get("/bars")
async def get_bars(request: Request, symbol: str = Query(min_length=1, max_length=16),
                   timeframe: str = Query("1Min", pattern="^[0-9]+(Min|Hour|Day)$"),
                   limit: int = Query(500, ge=10, le=2000)) -> dict:
    engine = _engine(request)
    symbol = symbol.strip().upper()
    data = await engine.ensure_data()
    df = data.frame(symbol, timeframe, limit=limit)
    if df.empty:
        try:
            if data.is_synthetic:
                df = await data.provider.get_bars(symbol, timeframe, limit=limit)
            else:
                from datetime import timedelta as _td

                end = utcnow()
                start = end - _td(days=max(1, limit // 390 + 2))
                df = await data.history(symbol, timeframe, start, end, prefer_cache=True)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"data fetch failed: {exc}") from exc
    bars = [
        {
            "t": int(ts.timestamp()),
            "o": round(float(r["open"]), 4),
            "h": round(float(r["high"]), 4),
            "l": round(float(r["low"]), 4),
            "c": round(float(r["close"]), 4),
            "v": float(r["volume"]),
        }
        for ts, r in df.iterrows()
    ]
    return {"symbol": symbol, "timeframe": timeframe, "bars": bars}


@router.get("/quotes")
async def get_quotes(request: Request) -> list[dict]:
    return _engine(request).quotes_payload()


# --------------------------------------------------------------- trading --

@router.get("/positions")
async def get_positions(request: Request) -> list[dict]:
    # =============================================================================
    # [MODIFIED 2026-11-04]: Enrich GET /positions with Live Stops & Targets
    # ORIGINAL INTENT: Only enriched lot.strategy, returning null stop_loss and take_profit
    # on REST calls upon page load/refresh, rendering blank dashes in the UI table.
    # REASON FOR CHANGE: Cross-reference engine._active_stops, lot.stop_loss, strategy targets,
    # and 2R risk geometry so initial page load and refreshes display live stops and targets.
    # SAFE ROLLBACK: Previous loop preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # engine = _engine(request)
    # if engine.broker is None:
    #     return []
    # positions = await engine.broker.positions()
    # out = []
    # for p in positions:
    #     payload = p.to_payload()
    #     lot = engine.portfolio._lots.get(p.symbol.upper())
    #     if lot:
    #         payload["strategy"] = lot.strategy
    #     out.append(payload)
    # return out
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    engine = _engine(request)
    if engine.broker is None:
        return []
    positions = await engine.broker.positions()
    return engine.enrich_positions(positions)
    # =============================================================================


def _require_live_broker(engine) -> None:
    """Reject close/flatten against a stale broker left over from a stopped
    engine (broker object survives stop(); its positions may be stale).
    Halted is allowed: flattening is exactly what a halted engine needs."""
    state = str(getattr(engine, "state", "stopped"))
    if state == "stopped" or getattr(engine, "broker", None) is None:
        raise HTTPException(status_code=409,
                            detail="Engine is not running; refusing to act "
                                   "on a stale broker connection")


@router.post("/positions/{symbol}/close")
async def close_position(symbol: str, request: Request) -> dict:
    engine = _engine(request)
    _require_live_broker(engine)
    try:
        order = await engine.close_symbol(symbol)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if order is None:
        raise HTTPException(status_code=404, detail=f"No open position in {symbol.upper()}")
    return order.model_dump(mode="json")


@router.post("/flatten")
async def flatten(request: Request) -> dict:
    engine = _engine(request)
    _require_live_broker(engine)
    try:
        await engine.flatten()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # ok must reflect reality: engine.flatten() swallows partial failures
    # into its retry loop, so verify flatness before reporting success.
    try:
        remaining = await engine.broker.positions()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"flatten submitted but flatness "
                                   f"could not be verified: {exc}") from exc
    if remaining:
        return JSONResponse(status_code=409, content={
            "ok": False,
            "remaining": [getattr(pos, "symbol", "?") for pos in remaining],
            "detail": "flatten incomplete; positions remain open"})
    return {"ok": True, "remaining": []}


@router.get("/orders")
async def get_orders(request: Request) -> list[dict]:
    return _engine(request).orders_payload()


class ManualOrderBody(_StrictBody):
    symbol: str
    side: OrderSide
    qty: float = Field(gt=0, le=100_000)
    order_type: OrderType = OrderType.MARKET
    limit_price: float | None = Field(default=None, gt=0)


@router.post("/orders")
async def submit_order(body: ManualOrderBody, request: Request) -> dict:
    """Operator override: bypasses strategy sizing/risk gates by design.

    Still enforced: engine running + manual kill switch (in
    engine.manual_order) and allow_short_trades for orders that would open
    or enlarge a short. Closing/reducing a long is always allowed.
    """
    engine = _engine(request)
    if body.order_type == OrderType.LIMIT and body.limit_price is None:
        raise HTTPException(status_code=400, detail="limit_price required for limit orders")
    if body.side == OrderSide.SELL and not engine.risk_config.allow_short_trades:
        held = 0.0
        if getattr(engine, "broker", None) is not None:
            try:
                for pos in await engine.broker.positions():
                    if pos.symbol.upper() == body.symbol.strip().upper():
                        held = float(pos.qty)
                        break
            except Exception as exc:  # noqa: BLE001 - fail closed on shorts
                raise HTTPException(
                    status_code=502,
                    detail=f"cannot verify existing position before sell: {exc}"
                ) from exc
        if body.qty > max(held, 0.0):
            raise HTTPException(
                status_code=403,
                detail="allow_short_trades is off: this sell would open/enlarge "
                       f"a short (held long qty={held})")
    req = OrderRequest(
        symbol=body.symbol.upper(),
        side=body.side,
        qty=body.qty,
        order_type=body.order_type,
        limit_price=body.limit_price,
        strategy="manual",
        reason="manual order",
    )
    try:
        order = await engine.manual_order(req)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**order.model_dump(mode="json"), "operator_override": True}


@router.get("/trades")
async def get_trades(request: Request, limit: int = Query(200, ge=1, le=2000)) -> list[dict]:
    engine = _engine(request)
    if engine.portfolio is not None and engine.portfolio.trades:
        live = [t.model_dump(mode="json") for t in reversed(engine.portfolio.trades[-limit:])]
        return live
    return _db(request).recent_trades(mode=engine.mode, limit=limit)


# --------------------------------------------------------- observability --

@router.get("/logs")
async def get_logs(request: Request, limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    return [e.model_dump(mode="json") for e in applog.recent(limit)]


@router.get("/insights")
async def get_insights(request: Request, limit: int = Query(30, ge=1, le=500)) -> list[dict]:
    return [i.model_dump(mode="json") for i in _engine(request).insights.recent(limit)]


@router.get("/metrics")
async def get_metrics(request: Request) -> dict:
    return _engine(request).metrics_payload()


# ---------------------------------------------------------------- config --

@router.get("/settings")
async def get_settings_route(request: Request) -> dict:
    engine = _engine(request)
    s = engine.settings
    return {
        "mode": engine.mode,
        "risk": engine.risk_config.model_dump(),
        "gemini": engine.status().get("gemini"),
        "data_provider": s.resolve_data_provider(engine.mode),
        "broker": s.broker,
        "live_trading_enabled": s.enable_live_trading,
        "has_alpaca_keys": s.has_alpaca_keys,
        "poll_interval_sec": s.poll_interval_sec,
        "paper_starting_cash": s.paper_starting_cash,
        "enable_mover_screener": s.enable_mover_screener,
    }


@router.put("/settings/risk")
async def put_risk(request: Request, body: dict) -> dict:
    _reject_unknown_risk_keys(body)
    _reject_above_ceilings(body)
    try:
        cfg = _engine(request).update_risk_config(body)
    except Exception as exc:  # noqa: BLE001 - pydantic validation detail
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return cfg.model_dump()


# =============================================================================
# [MODIFIED 2026-10-16]: Add endpoints to sync and export presets
# ORIGINAL INTENT: Settings were modified only via individual endpoints.
# REASON FOR CHANGE: Enable 1-click preset sync and export between multiple bots.
# SAFE ROLLBACK: Remove post_settings_sync and post_settings_export endpoints.
# -----------------------------------------------------------------------------
# [NEW CODE]:
@router.post("/settings/sync")
async def post_settings_sync(request: Request) -> dict:
    """Apply the active preset to the live engine.

    Status codes: 404 preset file missing, 409 preset mode != engine mode,
    422 preset fails validation, 207 partially applied (per-item failures
    listed, ok=False), 200 fully applied.

    Preset re-export is suppressed during apply so intermediate states
    never overwrite the preset being synced from.
    """
    import json as _json

    from app.core.settings_sync import get_preset_path, import_active_preset
    engine = _engine(request)
    preset_path = get_preset_path()
    if not preset_path.exists():
        raise HTTPException(status_code=404,
                            detail=f"Active preset file not found: {preset_path}")
    try:
        raw = _json.loads(preset_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422,
                            detail=f"Preset is not valid JSON: {exc}") from exc
    if isinstance(raw, dict) and raw.get("mode") and raw["mode"] != engine.mode:
        raise HTTPException(
            status_code=409,
            detail=f"Preset mode {raw['mode']!r} != engine mode {engine.mode!r}")
    defaults = {st.name: st.default_params for st in engine.strategies}
    errors = validate_preset_payload(raw, defaults)
    if errors:
        raise HTTPException(status_code=422,
                            detail={"preset_validation_errors": errors})
    data = import_active_preset(engine.db, engine.mode)
    if data is None:
        raise HTTPException(status_code=409,
                            detail="Preset import refused (mode/hash/validation)")

    failures: list[dict] = []
    applied: list[str] = []
    engine._suppress_preset_export = True
    try:
        return _apply_preset_sync(engine, data, failures, applied)
    finally:
        engine._suppress_preset_export = False


def _apply_preset_sync(engine, data, failures, applied) -> dict:
    if data.get("risk_config"):
        try:
            _reject_unknown_risk_keys(data["risk_config"])
            engine.update_risk_config(data["risk_config"])
            applied.append("risk_config")
        except HTTPException as exc:
            failures.append({"item": "risk_config", "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001
            failures.append({"item": "risk_config", "error": str(exc)})
    for name, cfg in (data.get("strategies") or {}).items():
        try:
            engine.update_strategy(name, cfg.get("enabled"), cfg.get("params"))
            applied.append(f"strategy:{name}")
        except Exception as exc:  # noqa: BLE001 - surfaced, not swallowed
            failures.append({"item": f"strategy:{name}", "error": str(exc)})
    # Pinned symbols: no engine apply-method exists; use public attrs only.
    if data.get("pinned_symbols") is not None:
        try:
            pinned = {str(x).strip().upper()
                      for x in data["pinned_symbols"] if str(x).strip()}
            engine.pinned_symbols = pinned
            engine.watchlist = sorted(set(engine.watchlist) | pinned)
            scanner = getattr(engine, "scanner", None)
            if scanner is not None:
                scanner.core_watchlist = sorted(pinned)
            applied.append("pinned_symbols")
        except Exception as exc:  # noqa: BLE001
            failures.append({"item": "pinned_symbols", "error": str(exc)})
    # Gemini settings: apply to the live council (enabled also flows via
    # risk_config.enable_ai_agent_gate; model has no risk field).
    gemini_cfg = data.get("gemini_settings") or {}
    if gemini_cfg:
        council = getattr(engine, "gemini_council", None)
        if council is None:
            failures.append({"item": "gemini_settings",
                             "error": "gemini council not initialized"})
        else:
            try:
                if "enabled" in gemini_cfg:
                    council.enabled = bool(gemini_cfg["enabled"])
                if gemini_cfg.get("model"):
                    council.model = str(gemini_cfg["model"]).strip()
                applied.append("gemini_settings")
            except Exception as exc:  # noqa: BLE001
                failures.append({"item": "gemini_settings", "error": str(exc)})
    body = {"ok": not failures, "applied": applied, "failures": failures,
            "message": ("Settings synchronized from active preset"
                        if not failures else
                        "Preset partially applied; see failures")}
    if failures:
        applog.error("routes", f"settings sync partial failure: {failures}")
        return JSONResponse(status_code=207, content=body)
    engine.publish("status", engine.status())
    return body


@router.post("/settings/export")
async def post_settings_export(request: Request) -> dict:
    """Export DB settings to the preset file; failure is never ok=True.

    409 in demo mode (export is a no-op there by design), 422 when the
    payload fails validation (settings_sync refuses to write it), 200 with
    ok=False + diverted=True when written to the .db-export.json side file.
    """
    from app.core.settings_sync import export_active_preset
    engine = _engine(request)
    if engine.mode == "demo":
        raise HTTPException(
            status_code=409,
            detail="Preset export skipped in demo mode "
                   "(would clobber the paper preset)")
    try:
        data = export_active_preset(engine.db, engine.mode)
    except Exception as exc:  # noqa: BLE001
        applog.error("routes", f"preset export failed: {exc}")
        raise HTTPException(status_code=500,
                            detail=f"Preset export failed: {exc}") from exc
    if not data:
        raise HTTPException(status_code=409,
                            detail="Preset export produced no payload")
    defaults = {st.name: st.default_params for st in engine.strategies}
    errors = validate_preset_payload(data, defaults)
    if errors:
        return JSONResponse(status_code=422, content={
            "ok": False, "preset": data,
            "detail": "Export refused: payload failed validation",
            "preset_validation_errors": errors})
    if data.get("diverted"):
        return {"ok": False, "diverted": True,
                "exported_to": data.get("exported_to"), "preset": data,
                "detail": "DB not synced from preset; export diverted to "
                          "side file, active preset unchanged"}
    return {"ok": True, "preset": data}
# =============================================================================


class GeminiSettingsBody(_StrictBody):
    enabled: bool | None = None
    model: str | None = None
    api_key: str | None = None


@router.get("/settings/gemini")
async def get_gemini_settings(request: Request) -> dict:
    engine = _engine(request)
    council = getattr(engine, "gemini_council", None)
    if council is None:
        # [MODIFIED 2026-12-18]: Fallback model aligned to gemini-3-flash-preview (was gemini-3.5-flash)
        # return {"enabled": False, "model": engine.settings.gemini_model or "gemini-3.5-flash", "has_key": False, "mode": "disabled"}
        # =============================================================================
        # [MODIFIED 2026-12-19]: Fallback model aligned to gemini-3.1-flash-lite (was gemini-3-flash-preview)
        # [PREVIOUS CODE - PRESERVED]:
        # return {"enabled": False, "model": engine.settings.gemini_model or "gemini-3-flash-preview", "has_key": False, "mode": "disabled"}
        # [NEW CODE]:
        return {"enabled": False, "model": engine.settings.gemini_model or "gemini-3.1-flash-lite", "has_key": False, "mode": "disabled"}
        # =============================================================================
    return {
        "enabled": council.enabled,
        "model": council.model,
        "has_key": bool(council.api_key),
        "mode": "live_llm" if council.enabled and council.api_key else ("local_quant" if council.enabled else "disabled"),
    }


@router.put("/settings/gemini")
async def put_gemini_settings(body: GeminiSettingsBody, request: Request) -> dict:
    """Persist Gemini toggle/model coherently.

    Single sources of truth on restart: enabled <- risk_config
    .enable_ai_agent_gate, model <- DB gemini_settings.model. The API key
    is runtime-only (never persisted; set GEMINI_API_KEY in .env), so no
    has_key flag is stored -- it would lie after a restart.
    """
    engine = _engine(request)
    council = getattr(engine, "gemini_council", None)
    if council is None:
        raise HTTPException(status_code=400, detail="Gemini Council not initialized")
    if body.model is not None and not body.model.strip():
        raise HTTPException(status_code=422, detail="model must be non-empty")
    if body.enabled is not None:
        # Persist the gate first; if this fails nothing else changes, so the
        # live council can never diverge from what a restart would restore.
        try:
            engine.update_risk_config({"enable_ai_agent_gate": body.enabled})
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=500,
                detail=f"failed to persist enable_ai_agent_gate: {exc}") from exc
        council.enabled = body.enabled
    if body.model is not None:
        council.model = body.model.strip()
    if body.api_key is not None:
        council.api_key = body.api_key.strip()
    overrides = engine.db.get_setting("gemini_settings", mode=engine.mode) or {}
    overrides.pop("has_key", None)
    overrides["enabled"] = council.enabled
    overrides["model"] = council.model
    engine.db.set_setting("gemini_settings", overrides, mode=engine.mode)
    preset_exported = True
    try:
        from app.core.settings_sync import export_active_preset
        exported = export_active_preset(engine.db, engine.mode)
        preset_exported = bool(exported) and not exported.get("diverted")
    except Exception as exc:  # noqa: BLE001
        preset_exported = False
        applog.error("routes", f"Preset export failed on gemini update: {exc}")
    engine.publish("status", engine.status())
    return {
        "enabled": council.enabled,
        "model": council.model,
        "has_key": bool(council.api_key),
        "preset_exported": preset_exported,
        "mode": "live_llm" if council.enabled and council.api_key else ("local_quant" if council.enabled else "disabled"),
    }


@router.get("/strategies")
async def get_strategies(request: Request) -> list[dict]:
    return [s.describe() for s in _engine(request).strategies]


class StrategyBody(_StrictBody):
    enabled: bool | None = None
    params: dict | None = None


@router.put("/strategies/{name}")
async def put_strategy(name: str, body: StrategyBody, request: Request) -> dict:
    engine = _engine(request)
    if name not in {st.name for st in engine.strategies}:
        raise HTTPException(status_code=404, detail=f"Unknown strategy {name!r}")
    try:
        return engine.update_strategy(name, body.enabled, body.params)
    except ValueError as exc:  # unknown/invalid params
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# -------------------------------------------------------------------- ai --

@router.get("/ai/model")
async def get_model(request: Request) -> dict:
    return _engine(request).model.info()


class TrainBody(_StrictBody):
    symbols: list[str] | None = Field(default=None, min_length=1, max_length=500)
    # NOTE: days is a plain int (not int | None); sending null is a 422.
    days: int = Field(default=30, ge=2, le=365)


@router.post("/ai/train")
async def train_model(body: TrainBody, request: Request) -> dict:
    lock = request.app.state.train_lock
    if lock.locked():
        raise HTTPException(status_code=409, detail="A training run is already in progress")
    symbols = None
    if body.symbols is not None:
        symbols = sorted({x.strip().upper() for x in body.symbols if x.strip()})
        if not symbols:
            raise HTTPException(status_code=400, detail="symbols must be non-empty")
    async with lock:
        try:
            return await _engine(request).train_model(symbols, body.days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - mapped, not a bare 500 trace
            applog.error("ai.train", f"Training failed: {exc}")
            raise HTTPException(status_code=500,
                                detail=f"Training failed: {exc}") from exc


# -------------------------------------------------------------- backtest --

# =============================================================================
# [MODIFIED 2026-10-20]: Support ISO timestamps with 'Z', 'start'/'end' aliases, and risk override in BacktestBody
# ORIGINAL INTENT: BacktestBody only accepted start_date/end_date without 'Z' handling, and forced engine.risk_config.
# REASON FOR CHANGE: Enable exact benchmark replay payloads containing start, end, and custom risk overrides.
# SAFE ROLLBACK: Previous BacktestBody and post_backtest logic preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# class BacktestBody(BaseModel):
#     symbols: list[str]
#     days: int | None = Field(default=None, ge=1, le=90)
#     start_date: str | None = None
#     end_date: str | None = None
#     starting_cash: float = Field(default=100_000.0, gt=0)
#     use_ml_gate: bool = True
#     disable_scanner: bool = False
#     strategies: dict[str, dict] | None = None
# -----------------------------------------------------------------------------
# [NEW CODE]:
# =============================================================================
# [MODIFIED 2026-11-11]: Default disable_scanner to True in BacktestBody
# ORIGINAL INTENT: disable_scanner: bool = False in BacktestBody.
# REASON FOR CHANGE: Match BacktestParams default to prevent candidate pool injection freeze.
# SAFE ROLLBACK: Preserved below as comment.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# class BacktestBody(BaseModel):
#     symbols: list[str]
#     days: int | None = Field(default=None, ge=1, le=90)
#     start_date: str | None = None
#     end_date: str | None = None
#     start: str | None = None
#     end: str | None = None
#     starting_cash: float = Field(default=100_000.0, gt=0)
#     use_ml_gate: bool = True
#     disable_scanner: bool = False
#     strategies: dict[str, dict] | None = None
#     risk: dict | None = None
# -----------------------------------------------------------------------------
# [NEW CODE]:
class BacktestBody(_StrictBody):
    symbols: list[str] = Field(max_length=500)

    @model_validator(mode="after")
    def _check_unpinned_scan(self):
        if not self.symbols and self.disable_scanner:
            raise ValueError("Enable the scanner to run without pinned symbols")
        return self
    days: int | None = Field(default=None, ge=1, le=90)
    start_date: str | None = None
    end_date: str | None = None
    start: str | None = None
    end: str | None = None
    starting_cash: float = Field(default=100_000.0, gt=0)
    commission_per_share: float = Field(default=0.0035, ge=0.0, allow_inf_nan=False)
    slippage_bps: float = Field(default=5.0, ge=0.0, allow_inf_nan=False)
    core_watchlist: list[str] | None = Field(default=None, min_length=1, max_length=500)
    use_ml_gate: bool = True
    disable_scanner: bool = True
    strategies: dict[str, dict] | None = None
    risk: dict | None = None
# =============================================================================
# =============================================================================


@router.post("/backtest")
async def post_backtest(body: BacktestBody, request: Request) -> dict:
    engine = _engine(request)
    hub = request.app.state.hub
    lock = request.app.state.backtest_lock
    # --- validate everything cheap before taking the lock / loading data ---
    symbols = sorted({x.strip().upper() for x in body.symbols if x.strip()})
    if not symbols and (body.symbols or body.disable_scanner):
        raise HTTPException(status_code=400, detail="symbols must be non-empty")
    core_watchlist = None
    if body.core_watchlist is not None:
        core_watchlist = sorted({x.strip().upper()
                                  for x in body.core_watchlist if x.strip()})
        if not core_watchlist:
            raise HTTPException(status_code=400,
                                detail="core_watchlist must be non-empty")
    if (body.start_date and body.start) or (body.end_date and body.end):
        raise HTTPException(status_code=400,
                            detail="pass start_date/end_date OR start/end, not both")
    start_raw = body.start_date or body.start
    end_raw = body.end_date or body.end
    if bool(start_raw) != bool(end_raw):
        raise HTTPException(status_code=400,
                            detail="start and end must be given as a pair")
    if start_raw and body.days is not None:
        raise HTTPException(status_code=400,
                            detail="pass either days or start/end, not both")
    if body.strategies is not None:
        known = {st.name for st in engine.strategies}
        unknown_strats = sorted(set(body.strategies) - known)
        if unknown_strats:
            raise HTTPException(status_code=400,
                                detail=f"Unknown strategies: {unknown_strats}")
    risk_cfg = engine.risk_config
    if body.risk:
        _reject_unknown_risk_keys(body.risk)
        try:
            risk_cfg = RiskConfig(**{**engine.risk_config.model_dump(),
                                     **body.risk})
        except Exception as exc:  # noqa: BLE001 - pydantic validation detail
            raise HTTPException(status_code=400,
                                detail=f"Invalid risk override: {exc}") from exc
    if start_raw and end_raw:
        from zoneinfo import ZoneInfo
        ET = ZoneInfo("America/New_York")
        try:
            start = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
            end = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid date format") from exc
        if start.tzinfo is None:
            start = start.replace(tzinfo=ET)
        if end.tzinfo is None:
            end = end.replace(tzinfo=ET)
        if "T" not in start_raw:
            start = start.replace(hour=9, minute=30, second=0, microsecond=0)
        if "T" not in end_raw:
            end = end.replace(hour=16, minute=0, second=0, microsecond=0)
        if end <= start:
            raise HTTPException(status_code=400,
                                detail="end must be after start")
    else:
        end = utcnow()
        start = end - timedelta(days=body.days or 5)

    if lock.locked():
        raise HTTPException(status_code=409, detail="A backtest is already running")
    async with lock:
        try:
            data = await engine.ensure_data()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502,
                                detail=f"data unavailable: {exc}") from exc

        # Use user-specified strategies or inherit live engine strategy enabled/disabled states
        strat_overrides = body.strategies
        if strat_overrides is None and hasattr(engine, "strategies"):
            strat_overrides = {st.name: {"enabled": st.enabled, "params": st.params} for st in engine.strategies}

        params = BacktestParams(
            symbols=symbols,
            start=start,
            end=end,
            starting_cash=body.starting_cash,
            slippage_bps=body.slippage_bps,
            commission_per_share=body.commission_per_share,
            use_ml_gate=body.use_ml_gate,
            disable_scanner=body.disable_scanner,
            strategies=strat_overrides,
            risk=risk_cfg,
            core_watchlist=core_watchlist,
        )
        try:
            result: BacktestResult = await run_backtest(
                data,
                engine.model,
                params,
                on_progress=lambda frac: hub.publish("backtest_progress", {"progress": round(frac, 3)}),
            )
        except ValueError as exc:
            hub.publish("backtest_progress", {"progress": -1.0, "error": str(exc)})
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            hub.publish("backtest_progress", {"progress": -1.0, "error": str(exc)})
            applog.error("backtest", f"Backtest failed: {exc}")
            raise HTTPException(status_code=500, detail=f"Backtest failed: {exc}") from exc
        payload = result.model_dump(mode="json")
        summary = {
            "symbols": params.symbols,
            "days": body.days if body.days is not None else max(1, (end - start).days),
            "total_return_pct": result.metrics.get("total_return_pct"),
            "max_drawdown_pct": result.metrics.get("max_drawdown_pct"),
            "total_trades": result.metrics.get("total_trades"),
            "win_rate": result.metrics.get("win_rate"),
        }
        _db(request).save_backtest(result.id, result.created_at, summary, payload)
        hub.publish("backtest_progress", {"progress": 1.0})
        return payload


@router.get("/backtests")
async def list_backtests(request: Request) -> list[dict]:
    return _db(request).list_backtests()


@router.get("/backtests/{run_id}")
async def get_backtest(run_id: str, request: Request) -> dict:
    payload = _db(request).get_backtest(run_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="backtest not found")
    return payload
