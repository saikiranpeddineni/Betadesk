"""REST API.

Everything the dashboard does goes through these routes; the WebSocket at
/ws streams live updates. All state lives in app.state (engine, db, hub).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.backtest.engine import BacktestParams, BacktestResult, run_backtest
from app.core.domain import OrderRequest, OrderSide, OrderType, utcnow
from app.core.logging import applog
from app.risk.manager import RiskConfig

router = APIRouter(prefix="/api")


def _engine(request: Request):  # noqa: ANN202
    return request.app.state.engine


def _db(request: Request):  # noqa: ANN202
    return request.app.state.db


# ---------------------------------------------------------------- status --

@router.get("/status")
async def get_status(request: Request) -> dict:
    return _engine(request).status()


class StartBody(BaseModel):
    mode: str = "demo"
    confirm: str = ""


@router.post("/engine/start")
async def engine_start(body: StartBody, request: Request) -> dict:
    engine = _engine(request)
    try:
        await engine.start(body.mode, confirm=body.confirm)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return engine.status()


class StopBody(BaseModel):
    flatten: bool | None = None


@router.post("/engine/stop")
async def engine_stop(body: StopBody, request: Request) -> dict:
    engine = _engine(request)
    await engine.stop(flatten=body.flatten)
    return engine.status()


@router.post("/engine/reset-halt")
async def engine_reset_halt(request: Request) -> dict:
    engine = _engine(request)
    engine.reset_halt()
    return engine.status()


# ------------------------------------------------------------- watchlist --

class WatchlistBody(BaseModel):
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


class WatchlistPinBody(BaseModel):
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
async def get_bars(request: Request, symbol: str, timeframe: str = "1Min", limit: int = 500) -> dict:
    engine = _engine(request)
    symbol = symbol.upper()
    limit = max(10, min(limit, 2000))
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


@router.post("/positions/{symbol}/close")
async def close_position(symbol: str, request: Request) -> dict:
    engine = _engine(request)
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
    try:
        await engine.flatten()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/orders")
async def get_orders(request: Request) -> list[dict]:
    return _engine(request).orders_payload()


class ManualOrderBody(BaseModel):
    symbol: str
    side: OrderSide
    qty: float = Field(gt=0, le=100_000)
    order_type: OrderType = OrderType.MARKET
    limit_price: float | None = Field(default=None, gt=0)


@router.post("/orders")
async def submit_order(body: ManualOrderBody, request: Request) -> dict:
    engine = _engine(request)
    if body.order_type == OrderType.LIMIT and body.limit_price is None:
        raise HTTPException(status_code=400, detail="limit_price required for limit orders")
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
    return order.model_dump(mode="json")


@router.get("/trades")
async def get_trades(request: Request, limit: int = 200) -> list[dict]:
    engine = _engine(request)
    if engine.portfolio is not None and engine.portfolio.trades:
        live = [t.model_dump(mode="json") for t in reversed(engine.portfolio.trades[-limit:])]
        return live
    return _db(request).recent_trades(mode=engine.mode, limit=limit)


# --------------------------------------------------------- observability --

@router.get("/logs")
async def get_logs(request: Request, limit: int = 200) -> list[dict]:
    return [e.model_dump(mode="json") for e in applog.recent(limit)]


@router.get("/insights")
async def get_insights(request: Request, limit: int = 30) -> list[dict]:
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
    from app.core.settings_sync import import_active_preset
    engine = _engine(request)
    data = import_active_preset(engine.db, engine.mode)
    if data is None:
        # [MODIFIED 2026-12-09]: A missing or mismatched preset is unavailable for this mode.
        # raise HTTPException(status_code=404, detail="Active preset file not found")
        raise HTTPException(status_code=404, detail="No active preset available for the current mode")
    if "risk_config" in data and data["risk_config"]:
        engine.update_risk_config(data["risk_config"])
    if "strategies" in data and data["strategies"]:
        for name, cfg in data["strategies"].items():
            try:
                engine.update_strategy(name, cfg.get("enabled"), cfg.get("params"))
            except Exception:
                pass
    return {"ok": True, "message": "Settings synchronized from active preset"}


@router.post("/settings/export")
async def post_settings_export(request: Request) -> dict:
    from app.core.settings_sync import export_active_preset
    engine = _engine(request)
    data = export_active_preset(engine.db, engine.mode)
    return {"ok": True, "preset": data}
# =============================================================================


class GeminiSettingsBody(BaseModel):
    enabled: bool | None = None
    model: str | None = None
    api_key: str | None = None


@router.get("/settings/gemini")
async def get_gemini_settings(request: Request) -> dict:
    engine = _engine(request)
    council = getattr(engine, "gemini_council", None)
    if council is None:
        return {"enabled": False, "model": "gemini-1.5-flash", "has_key": False, "mode": "disabled"}
    return {
        "enabled": council.enabled,
        "model": council.model,
        "has_key": bool(council.api_key),
        "mode": "live_llm" if council.enabled and council.api_key else ("local_quant" if council.enabled else "disabled"),
    }


@router.put("/settings/gemini")
async def put_gemini_settings(body: GeminiSettingsBody, request: Request) -> dict:
    engine = _engine(request)
    council = getattr(engine, "gemini_council", None)
    if council is None:
        raise HTTPException(status_code=400, detail="Gemini Council not initialized")
    if body.enabled is not None:
        council.enabled = body.enabled
    if body.model is not None and body.model.strip():
        council.model = body.model.strip()
    if body.api_key is not None:
        council.api_key = body.api_key.strip()

    overrides = engine.db.get_setting("gemini_settings", mode=engine.mode) or {}
    overrides["enabled"] = council.enabled
    overrides["model"] = council.model
    if body.api_key is not None:
        overrides["has_key"] = bool(council.api_key)
    engine.db.set_setting("gemini_settings", overrides, mode=engine.mode)
    # Keep risk_config gate (single source) in sync with the toggle.
    try:
        engine.update_risk_config({"enable_ai_agent_gate": council.enabled})
    except Exception:
        pass
    # =============================================================================
    # [MODIFIED 2026-10-16]: Export active preset on Gemini settings update
    # ORIGINAL INTENT: Settings were saved only to local SQLite database.
    # REASON FOR CHANGE: Keep version-controlled active_settings.json synchronized on Gemini toggle.
    # SAFE ROLLBACK: Remove export_active_preset call.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    try:
        from app.core.settings_sync import export_active_preset
        export_active_preset(engine.db, engine.mode)
    except Exception as exc:
        applog.error("routes", f"Preset export failed on gemini update: {exc}")
    # =============================================================================
    engine.publish("status", engine.status())
    return {
        "enabled": council.enabled,
        "model": council.model,
        "has_key": bool(council.api_key),
        "mode": "live_llm" if council.enabled and council.api_key else ("local_quant" if council.enabled else "disabled"),
    }


@router.get("/strategies")
async def get_strategies(request: Request) -> list[dict]:
    return [s.describe() for s in _engine(request).strategies]


class StrategyBody(BaseModel):
    enabled: bool | None = None
    params: dict | None = None


@router.put("/strategies/{name}")
async def put_strategy(name: str, body: StrategyBody, request: Request) -> dict:
    try:
        return _engine(request).update_strategy(name, body.enabled, body.params)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# -------------------------------------------------------------------- ai --

@router.get("/ai/model")
async def get_model(request: Request) -> dict:
    return _engine(request).model.info()


class TrainBody(BaseModel):
    symbols: list[str] | None = None
    days: int = Field(default=30, ge=2, le=365)


@router.post("/ai/train")
async def train_model(body: TrainBody, request: Request) -> dict:
    lock = request.app.state.train_lock
    if lock.locked():
        raise HTTPException(status_code=409, detail="A training run is already in progress")
    async with lock:
        try:
            return await _engine(request).train_model(body.symbols, body.days)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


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
class BacktestBody(BaseModel):
    symbols: list[str]
    days: int | None = Field(default=None, ge=1, le=90)
    start_date: str | None = None
    end_date: str | None = None
    start: str | None = None
    end: str | None = None
    starting_cash: float = Field(default=100_000.0, gt=0)
    commission_per_share: float = Field(default=0.0035, ge=0.0, allow_inf_nan=False)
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
    if lock.locked():
        raise HTTPException(status_code=409, detail="A backtest is already running")
    async with lock:
        data = await engine.ensure_data()

        start_raw = body.start_date or body.start
        end_raw = body.end_date or body.end
        if start_raw and end_raw:
            from zoneinfo import ZoneInfo
            ET = ZoneInfo("America/New_York")
            try:
                start = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
                end = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=ET)
                if end.tzinfo is None:
                    end = end.replace(tzinfo=ET)
                if "T" not in start_raw:
                    start = start.replace(hour=9, minute=30, second=0, microsecond=0)
                if "T" not in end_raw:
                    end = end.replace(hour=16, minute=0, second=0, microsecond=0)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid date format") from exc
        else:
            end = utcnow()
            start = end - timedelta(days=body.days or 5)

        # Use user-specified strategies or inherit live engine strategy enabled/disabled states
        strat_overrides = body.strategies
        if strat_overrides is None and hasattr(engine, "strategies"):
            strat_overrides = {s.name: {"enabled": s.enabled, "params": s.params} for s in engine.strategies}

        # Apply risk configuration overrides if provided in backtest payload
        risk_cfg = engine.risk_config
        if body.risk:
            risk_dict = {**engine.risk_config.model_dump(), **body.risk}
            risk_cfg = RiskConfig(**risk_dict)

        params = BacktestParams(
            symbols=[s.upper() for s in body.symbols],
            start=start,
            end=end,
            starting_cash=body.starting_cash,
            commission_per_share=body.commission_per_share,
            use_ml_gate=body.use_ml_gate,
            disable_scanner=body.disable_scanner,
            strategies=strat_overrides,
            risk=risk_cfg,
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
            "days": body.days,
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
