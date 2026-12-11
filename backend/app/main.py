"""AlphaDesk application entrypoint.

Run from the repo root:
    uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8742

The FastAPI app serves the REST API, the /ws event stream, and (when built)
the production frontend from frontend/dist.

Security model: local-only, no login. Mutating requests and the /ws
upgrade must carry a local Origin/Host (or no Origin at all, for local
non-browser clients); see _LocalOriginGuardMiddleware. Widget/mobile reads
keep their optional WIDGET_SECRET_TOKEN. Do not bind beyond localhost
without adding real authentication first.
"""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager

# Workaround for asyncio Proactor issue on Windows (ConnectionResetError on websocket close)
if sys.platform == "win32":
    try:
        from asyncio.proactor_events import _ProactorBasePipeTransport
        _orig_call_connection_lost = _ProactorBasePipeTransport._call_connection_lost

        def _patched_call_connection_lost(self, exc):
            try:
                _orig_call_connection_lost(self, exc)
            except (ConnectionResetError, ConnectionAbortedError):
                pass

        _ProactorBasePipeTransport._call_connection_lost = _patched_call_connection_lost
    except ImportError:
        pass

from urllib.parse import urlparse

from fastapi import FastAPI, WebSocket
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.routes import router
from app.api.ws import EventHub
from app.config import FRONTEND_DIST, Settings, get_settings
from app.core.engine import TradingEngine
from app.core.logging import applog, configure_std_logging
from app.db.database import Database


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1",
                # Starlette TestClient default host; a browser cannot be
                # made to send this Host to 127.0.0.1 by a rebinding site
                # (Host comes from the URL hostname), so tests keep working.
                "testserver"}


def _host_is_local(host_header: str | None) -> bool:
    if not host_header:
        return True  # HTTP/1.0-style local clients; Origin check still applies
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8742
        host = host[1:].split("]", 1)[0]
    else:
        host = host.split(":", 1)[0]
    return host in _LOCAL_HOSTS


def _origin_is_local(origin: str | None) -> bool:
    if not origin:
        return True  # no-Origin local clients (curl/scripts/widget poller)
    parsed = urlparse(origin)
    return (parsed.hostname or "").lower() in _LOCAL_HOSTS


def _request_is_local(headers) -> bool:  # noqa: ANN001
    return (_origin_is_local(headers.get("origin"))
            and _host_is_local(headers.get("host")))


class _LocalOriginGuardMiddleware(BaseHTTPMiddleware):
    """CSRF / DNS-rebinding guard for mutating routes.

    A cross-site page in the operator's browser can POST to localhost, but
    it cannot forge a local Origin/Host; reject those with 403. Reads are
    left alone (widget token flow + dashboard GETs unchanged).
    """

    async def dispatch(self, request, call_next):  # noqa: ANN001, ANN202
        if request.method in ("POST", "PUT", "PATCH", "DELETE") \
                and not _request_is_local(request.headers):
            return JSONResponse(
                status_code=403,
                content={"detail": "Forbidden: mutating requests require a "
                                   "local Origin/Host"})
        return await call_next(request)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    db = Database(settings.resolved_db_path)
    engine = TradingEngine(settings, db)
    hub = EventHub()
    engine.publish = hub.publish
    # Dedupe applog sinks across create_app() calls (tests/reloads): prune
    # sinks bound to closed hubs, subscribe exactly one sink for this hub.
    sinks = getattr(applog, "_sinks", None)
    if isinstance(sinks, list):
        sinks[:] = [fn for fn in sinks
                    if not getattr(getattr(fn, "_event_hub", None),
                                   "closed", False)]

    def _log_sink(entry, _hub=hub):  # noqa: ANN001, ANN202
        _hub.publish("log", entry.model_dump(mode="json"))

    _log_sink._event_hub = hub  # type: ignore[attr-defined]
    applog.subscribe(_log_sink)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Configure std logging HERE, not at import time: uvicorn applies its
        # own dictConfig after module import, which disables pre-existing
        # loggers -- the 2026-08-25 session produced a 0-byte log file.
        configure_std_logging()
        hub.set_loop(asyncio.get_running_loop())
        # Data warmup failure must not prevent the API from starting: the
        # dashboard/status endpoints stay up in a degraded state and the
        # engine retries ensure_data() on start.
        try:
            await engine.ensure_data()
            app.state.data_ready = True
        except Exception as exc:  # noqa: BLE001
            app.state.data_ready = False
            applog.error("app", f"ensure_data failed at startup; API up in "
                                f"degraded mode: {exc}")
        applog.info("app", f"AlphaDesk v{__version__} ready -- mode={settings.mode}")
        yield
        try:
            await hub.close_all()
        except Exception as exc:  # noqa: BLE001
            applog.error("app", f"hub shutdown failed: {exc}")
        await engine.shutdown()

    app = FastAPI(title="AlphaDesk", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.db = db
    app.state.engine = engine
    app.state.hub = hub
    app.state.backtest_lock = asyncio.Lock()
    app.state.train_lock = asyncio.Lock()
    app.state.data_ready = False

    app.add_middleware(_LocalOriginGuardMiddleware)
    # CORS origins cover the Vite dev server, the actual bind port
    # (settings.port, used by `python -m app.main`), and canonical 8742.
    _cors_ports = {5173, 8742, settings.port}
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://{host}:{port}"
                       for port in sorted(_cors_ports)
                       for host in ("localhost", "127.0.0.1")],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # =============================================================================
    # [MODIFIED 2026-10-24]: Mount Secure Native Mobile UI Widget Router
    # ORIGINAL INTENT: Only included primary REST API router.
    # REASON FOR CHANGE: User directive ("make sure it starts and stops with server, and properly secured") -
    # mounts native /widget and /api/widget endpoints directly inside Betadesk without separate processes or Win32 hooks.
    # SAFE ROLLBACK: Remove widget_router line below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # app.include_router(router)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    app.include_router(router)
    from app.api.widget import widget_router
    app.include_router(widget_router)
    # =============================================================================

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        if not _request_is_local(ws.headers):
            await ws.close(code=4403)
            return
        bootstrap = {
            "status": engine.status(),
            "quotes": engine.quotes_payload(),
            "orders": engine.orders_payload(),
            "insights": [i.model_dump(mode="json") for i in engine.insights.recent(30)],
            "logs": [e.model_dump(mode="json") for e in applog.recent(100)],
            "metrics": engine.metrics_payload(),
        }
        if engine.broker is not None:
            try:
                # =============================================================================
                # [MODIFIED 2026-11-04]: Enrich bootstrap positions with live stops & targets
                # ORIGINAL INTENT: bootstrap only used raw p.to_payload(), leaving stop_loss & take_profit None on initial load.
                # REASON FOR CHANGE: Use engine.enrich_positions so initial WebSocket bootstrap contains stops and targets.
                # SAFE ROLLBACK: bootstrap["positions"] = [p.to_payload() for p in await engine.broker.positions()]
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # bootstrap["positions"] = [p.to_payload() for p in await engine.broker.positions()]
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                bootstrap["positions"] = engine.enrich_positions(await engine.broker.positions())
                # =============================================================================
                account = await engine.broker.account()
                day_pnl = engine.portfolio.day_pnl(account.equity) if engine.portfolio else 0.0
                base_eq = (engine.portfolio.session_start_equity or account.equity or 1.0) if engine.portfolio else 1.0
                bootstrap["account"] = {
                    "equity": account.equity,
                    "cash": account.cash,
                    "buying_power": account.buying_power,
                    "day_pnl": round(day_pnl, 2),
                    "day_pnl_pct": round(day_pnl / base_eq * 100.0, 3),
                    "drawdown_pct": round(engine.portfolio.drawdown_pct(account.equity), 2) if engine.portfolio else 0.0,
                }
            except Exception as exc:  # noqa: BLE001
                applog.warning("app", f"WS bootstrap broker fetch failed; "
                                      f"sending bootstrap without "
                                      f"positions/account: {exc}")
        await hub.handle(ws, bootstrap)

    if FRONTEND_DIST.exists():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
    else:
        @app.get("/")
        async def index_placeholder() -> dict:
            return {
                "app": "AlphaDesk API",
                "version": __version__,
                "note": "Frontend not built. Run the install script, or use `npm run dev` in frontend/ for development.",
                "docs": "/docs",
            }

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    s = get_settings()
    uvicorn.run(app, host=s.host, port=s.port)
