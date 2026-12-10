"""Mobile Live Widget Router for AlphaDesk.

Provides secure, read-only HTML and JSON endpoints for Android Home Screen Web Widgets.
Operates natively within the AlphaDesk server lifecycle on port 8788 -- starts and stops
automatically with the server, with zero external background processes or Win32 hooks.
"""

from __future__ import annotations

import os
import json
from typing import Optional
from zoneinfo import ZoneInfo
from datetime import datetime, time as dtime

import httpx
from fastapi import APIRouter, Request, Query, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse

widget_router = APIRouter(tags=["widget"])

NY_TZ = ZoneInfo("America/New_York")


def _is_authorized(request: Request, token: Optional[str]) -> bool:
    """Validate access token if WIDGET_SECRET_TOKEN is configured in environment."""
    expected_token = os.environ.get("WIDGET_SECRET_TOKEN")
    if not expected_token:
        return True
    header_token = request.headers.get("X-Widget-Token")
    return token == expected_token or header_token == expected_token


def _apply_security_headers(response: Response) -> None:
    """Enforce strict read-only financial data headers to prevent intermediary caching."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"


# =============================================================================
# [MODIFIED 2026-10-24]: Separate Today's Session Trades from Cumulative Lifetime Trades
# ORIGINAL INTENT: Read stats.get("win_rate") directly, which evaluated all 500 historical DB trades.
# REASON FOR CHANGE: On weekends/holidays with 0 trades, reporting 500 trades gave the false appearance of active trading today.
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# async def _get_live_engine_data(engine) -> dict:
#     """Extract live Day P&L, realized/unrealized, positions, and win rate matching TopBar."""
#     if engine is None:
#         return {
#             "day_pnl": 0.0,
#             "realized_pnl": 0.0,
#             "unrealized_pnl": 0.0,
#             "open_positions_count": 0,
#             "win_rate": 0.0,
#             "is_open": False,
#             "session_text": "🌙 Market Closed",
#         }
# 
#     account = None
#     positions = []
#     if getattr(engine, "broker", None) is not None:
#         try:
#             account = await engine.broker.account()
#             positions = await engine.broker.positions()
#         except Exception:
#             pass
# 
#     stats = engine.portfolio.stats() if getattr(engine, "portfolio", None) else {}
#     realized_val = stats.get("day_realized_pnl")
#     day_realized_pnl = float(realized_val if realized_val is not None else 0.0)
#     win_rate = float(stats.get("win_rate") or 0.0)
# 
#     # Identical to TopBar.tsx: anchor to session settlement baseline
#     if account is not None and getattr(engine, "portfolio", None) is not None:
#         day_pnl = round(engine.portfolio.day_pnl(account.equity), 2)
#         unrealized_pnl = round(day_pnl - day_realized_pnl, 2)
#     else:
#         unrealized_pnl = round(sum(float(getattr(p, "unrealized_pnl", 0.0) or 0.0) for p in positions), 2)
#         day_pnl = round(day_realized_pnl + unrealized_pnl, 2)
# 
#     is_open = engine.clock.is_open() if getattr(engine, "clock", None) else False
#     session_text = "● NYSE ACTIVE" if is_open else "🌙 Market Closed"
# 
#     return {
#         "day_pnl": day_pnl,
#         "realized_pnl": day_realized_pnl,
#         "unrealized_pnl": unrealized_pnl,
#         "open_positions_count": len(positions),
#         "win_rate": win_rate,
#         "is_open": is_open,
#         "session_text": session_text,
#     }
# -----------------------------------------------------------------------------
# [NEW CODE]:
async def _get_live_engine_data(engine) -> dict:
    """Extract live Day P&L, realized/unrealized, positions, and win rate matching TopBar."""
    if engine is None:
        return {
            "day_pnl": 0.0,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "open_positions_count": 0,
            "win_rate": 0.0,
            "day_trades_count": 0,
            "day_win_rate": 0.0,
            "lifetime_trades": 0,
            "lifetime_win_rate": 0.0,
            "is_open": False,
            "session_text": "🌙 Market Closed",
        }

    account = None
    positions = []
    if getattr(engine, "broker", None) is not None:
        try:
            account = await engine.broker.account()
            positions = await engine.broker.positions()
        except Exception:
            pass

    stats = engine.portfolio.stats() if getattr(engine, "portfolio", None) else {}
    realized_val = stats.get("day_realized_pnl")
    day_realized_pnl = float(realized_val if realized_val is not None else 0.0)
    lifetime_win_rate = float(stats.get("win_rate") or 0.0)
    lifetime_trades = int(stats.get("total_trades") or 0)

    # [MODIFIED 2026-12-09]: Preserve the broker equity-change baseline
    # for Day P&L. The residual after subtracting the local closed-trade
    # ledger also includes basis differences and account activity, so use
    # the marked open positions directly for unrealized P&L.
    unrealized_pnl = round(sum(float(p.unrealized_pnl) for p in positions), 2)
    if account is not None and getattr(engine, "portfolio", None) is not None:
        day_pnl = round(engine.portfolio.day_pnl(account.equity), 2)
        # unrealized_pnl = round(day_pnl - day_realized_pnl, 2)
    else:
        # unrealized_pnl = round(sum(float(getattr(p, "unrealized_pnl", 0.0) or 0.0) for p in positions), 2)
        day_pnl = round(day_realized_pnl + unrealized_pnl, 2)

    # Calculate strictly today's trades
    all_trades = engine.portfolio.trades if engine and getattr(engine, "portfolio", None) else []
    today_ny = datetime.now(NY_TZ).date()
    today_trades = []
    for t in all_trades:
        exit_dt = getattr(t, "exit_at", None)
        if exit_dt:
            t_date = exit_dt.astimezone(NY_TZ).date() if hasattr(exit_dt, "astimezone") else exit_dt.date()
            if t_date == today_ny:
                today_trades.append(t)
    day_trades_count = len(today_trades)
    day_wins = sum(1 for t in today_trades if float(getattr(t, "pnl", 0.0) or 0.0) > 0)
    day_win_rate = round(day_wins / day_trades_count * 100.0, 1) if day_trades_count > 0 else 0.0

    is_open = engine.clock.is_open() if getattr(engine, "clock", None) else False
    session_text = "● NYSE ACTIVE" if is_open else "🌙 Market Closed"

    return {
        "day_pnl": day_pnl,
        "realized_pnl": day_realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "open_positions_count": len(positions),
        "win_rate": day_win_rate,
        "day_trades_count": day_trades_count,
        "day_win_rate": day_win_rate,
        "lifetime_trades": lifetime_trades,
        "lifetime_win_rate": lifetime_win_rate,
        "is_open": is_open,
        "session_text": session_text,
    }
# =============================================================================


@widget_router.get("/api/widget")
async def widget_summary(
    request: Request,
    response: Response,
    sample: bool = Query(False, description="Return realistic sample preview data"),
    token: Optional[str] = Query(None, description="Optional secret token for secured access"),
) -> dict:
    """Secure read-only JSON summary endpoint for Android native AppWidgets."""
    if not _is_authorized(request, token):
        raise HTTPException(status_code=403, detail="Forbidden: Invalid widget token")
    
    _apply_security_headers(response)

    if sample:
        return {
            "title": "🟢 TOTAL P&L: +$1,248.50 (+2.4%)",
            "total_day_pnl": 1248.50,
            "realized_pnl": 850.00,
            "unrealized_pnl": 398.50,
            "session": "● NYSE ACTIVE (09:00 - 16:30 EST)",
            "betadesk": "🤖 Beta: +$820.00 (3 pos | 68% win)",
            "peak": "⚡ Peak: +$428.50 (2 pos | 75% win)",
            "unrealized": "Unrealized: +$398.50",
            "open_positions_count": 5,
            "win_rate": 68.0,
            "last_sync": datetime.now(NY_TZ).strftime("%H:%M:%S EST"),
        }

    engine = getattr(request.app.state, "engine", None)
    d = await _get_live_engine_data(engine)
    
    day_pnl = d["day_pnl"]
    tot_sign = "+" if day_pnl >= 0 else ""
    icon = "🟢" if day_pnl >= 0 else "🔴"

    return {
        "title": f"{icon} TOTAL P&L: {tot_sign}${day_pnl:.2f}",
        "total_day_pnl": day_pnl,
        "realized_pnl": d["realized_pnl"],
        "unrealized_pnl": d["unrealized_pnl"],
        "session": d["session_text"],
        "betadesk": f"🤖 Beta: {tot_sign}${day_pnl:.2f} ({d['open_positions_count']} pos | {d['win_rate']:.0f}%)",
        "peak": "⚡ Peak: Offline",
        "unrealized": f"Unrealized: ${d['unrealized_pnl']:+.2f}",
        "open_positions_count": d["open_positions_count"],
        "win_rate": d["win_rate"],
        "last_sync": datetime.now(NY_TZ).strftime("%H:%M:%S EST"),
    }


@widget_router.get("/widget", response_class=HTMLResponse)
async def widget_card_view(
    request: Request,
    response: Response,
    sample: bool = Query(True, description="Render sample data preview"),
    token: Optional[str] = Query(None, description="Optional secret token for secured access"),
) -> str:
    """Pixel-perfect standalone Widget Card UI designed specifically for Android Homescreens.
    
    Secured with no-store headers, strictly read-only, perfectly centered and constrained
    to 320px width to fit Samsung One UI 5x2 widget frame with zero clipping.
    """
    if not _is_authorized(request, token):
        raise HTTPException(status_code=403, detail="Forbidden: Invalid widget token")

    _apply_security_headers(response)

    if sample:
        disp_tot = "+$1,248.50"
        disp_tot_color = "var(--emerald)"
        disp_real = "+$850.00"
        disp_real_color = "var(--emerald)"
        disp_unreal = "+$398.50"
        disp_unreal_color = "var(--emerald)"
        disp_pos = "5 Trades"
        disp_beta_pnl = "+$820.00"
        disp_beta_pnl_color = "var(--cyan)"
        disp_beta_pos = "3"
        disp_beta_win = "68%"
        disp_session_text = "NYSE ACTIVE"
        disp_session_class = "badge-live"
        disp_peak_pnl = "+$428.50"
        disp_peak_pos = "2"
        disp_peak_win = "75%"
    else:
        engine = getattr(request.app.state, "engine", None)
        d = await _get_live_engine_data(engine)
        pnl = d["day_pnl"]
        sign = "+" if pnl >= 0 else "-"
        disp_tot = f"{sign}${abs(pnl):.2f}"
        disp_tot_color = "var(--emerald)" if pnl >= 0 else "var(--rose)"

        real = d["realized_pnl"]
        r_sign = "+" if real >= 0 else "-"
        disp_real = f"{r_sign}${abs(real):.2f}"
        disp_real_color = "var(--emerald)" if real >= 0 else "var(--rose)"

        unreal = d["unrealized_pnl"]
        u_sign = "+" if unreal >= 0 else "-"
        disp_unreal = f"{u_sign}${abs(unreal):.2f}"
        disp_unreal_color = "var(--emerald)" if unreal >= 0 else "var(--rose)"

        disp_pos = f"{d['open_positions_count']} Trades"
        disp_beta_pnl = disp_tot
        disp_beta_pnl_color = "var(--cyan)" if pnl >= 0 else "var(--rose)"
        disp_beta_pos = str(d["open_positions_count"])
        disp_beta_win = f"{d['win_rate']:.0f}%"

        disp_session_text = "NYSE ACTIVE" if d["is_open"] else "MARKET CLOSED"
        disp_session_class = "badge-live" if d["is_open"] else "badge-closed"
        disp_peak_pnl = "$0.00"
        disp_peak_pos = "0"
        disp_peak_win = "0%"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>AlphaDesk Widget</title>
    <style>
        :root {{
            --bg: #0d1117;
            --card-bg: rgba(22, 27, 34, 0.85);
            --card-border: #30363d;
            --emerald: #3fb950;
            --emerald-bg: rgba(63, 185, 80, 0.12);
            --emerald-border: rgba(63, 185, 80, 0.28);
            --cyan: #38bdf8;
            --cyan-bg: rgba(56, 189, 248, 0.08);
            --cyan-border: rgba(56, 189, 248, 0.24);
            --purple: #c084fc;
            --purple-bg: rgba(192, 132, 252, 0.08);
            --purple-border: rgba(192, 132, 252, 0.24);
            --rose: #f85149;
            --rose-bg: rgba(248, 81, 73, 0.12);
            --rose-border: rgba(248, 81, 73, 0.28);
            --text-main: #f0f6fc;
            --text-dim: #8b949e;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; user-select: none; -webkit-user-select: none; }}
        html, body {{
            background: transparent;
            width: 100%;
            height: 100%;
            margin: 0;
            padding: 0;
            box-sizing: border-box;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: flex-start;
            overflow: hidden;
        }}
        .widget-card {{
            width: 90%;
            max-width: 320px;
            margin: 2px auto;
            background: #11161d;
            border: 1px solid var(--card-border);
            border-radius: 12px;
            padding: 6px 8px;
            box-shadow: 0 4px 16px rgba(0,0,0,0.4);
            backdrop-filter: blur(12px);
            box-sizing: border-box;
        }}
        .header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; padding-bottom: 3px; padding-right: 26px; border-bottom: 1px solid rgba(255,255,255,0.06); }}
        .header-title {{ display: flex; align-items: center; gap: 5px; font-size: 9.5px; font-weight: 800; letter-spacing: 0.5px; text-transform: uppercase; color: var(--text-main); }}
        .icon-box {{ width: 16px; height: 16px; border-radius: 4px; background: var(--emerald-bg); border: 1px solid var(--emerald-border); display: flex; align-items: center; justify-content: center; font-size: 9px; }}
        .badge {{ display: flex; align-items: center; gap: 3px; font-size: 8px; font-weight: 700; padding: 2px 5px; border-radius: 10px; text-transform: uppercase; letter-spacing: 0.3px; }}
        .badge-live {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); color: var(--emerald); }}
        .badge-closed {{ background: rgba(139, 148, 158, 0.15); border: 1px solid rgba(139, 148, 158, 0.3); color: var(--text-dim); }}
        .dot {{ width: 5px; height: 5px; border-radius: 50%; background: var(--emerald); box-shadow: 0 0 6px var(--emerald); animation: pulse 2s infinite; }}
        @keyframes pulse {{ 0%, 100% {{ opacity: 1; transform: scale(1); }} 50% {{ opacity: 0.4; transform: scale(0.85); }} }}
        
        .hero {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); border-radius: 8px; padding: 5px 6px; text-align: center; margin-bottom: 4px; }}
        .hero-title {{ font-size: 8px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-dim); margin-bottom: 1px; }}
        .hero-pnl {{ font-size: 20px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: {disp_tot_color}; letter-spacing: -0.5px; line-height: 1.05; margin-bottom: 3px; text-shadow: 0 0 14px rgba(63, 185, 80, 0.25); }}
        
        .sub-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px; padding-top: 3px; border-top: 1px solid rgba(255,255,255,0.06); }}
        .sub-box {{ background: rgba(0, 0, 0, 0.45); border-radius: 5px; padding: 2px 2px; text-align: center; }}
        .sub-label {{ font-size: 7px; color: var(--text-dim); margin-bottom: 1px; text-transform: uppercase; font-weight: 600; }}
        .sub-val {{ font-size: 8.5px; font-weight: 800; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text-main); }}
        
        .bots-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 4px; }}
        .bot-card {{ border-radius: 8px; padding: 4px 6px; }}
        .bot-beta {{ background: var(--cyan-bg); border: 1px solid var(--cyan-border); }}
        .bot-peak {{ background: var(--purple-bg); border: 1px solid var(--purple-border); }}
        .bot-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 2px; }}
        .bot-name {{ font-size: 8.5px; font-weight: 800; }}
        .bot-name-beta {{ color: var(--cyan); }}
        .bot-name-peak {{ color: var(--purple); }}
        .bot-tag {{ font-size: 6.5px; font-weight: 800; padding: 1px 3px; border-radius: 3px; text-transform: uppercase; }}
        .bot-tag-beta {{ background: rgba(56, 189, 248, 0.2); color: #bae6fd; }}
        .bot-tag-peak {{ background: rgba(192, 132, 252, 0.2); color: #f3e8ff; }}
        .bot-pnl {{ font-size: 13px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-bottom: 1px; line-height: 1.1; }}
        .bot-pnl-beta {{ color: {disp_beta_pnl_color}; }}
        .bot-pnl-peak {{ color: var(--purple); }}
        .bot-meta {{ display: flex; justify-content: space-between; font-size: 7.5px; color: var(--text-dim); font-weight: 600; line-height: 1.1; }}
        .bot-meta b {{ color: var(--text-main); }}
    </style>
</head>
<body>
    <div class="widget-card">
        <div class="header">
            <div class="header-title">
                <div class="icon-box">📈</div>
                <span>AlphaDesk Live Widget</span>
            </div>
            <div id="sessionBadge" class="badge {disp_session_class}">
                <span id="sessionDot" class="dot"></span>
                <span id="sessionText">{disp_session_text}</span>
            </div>
        </div>

        <div id="heroCard" class="hero">
            <div class="hero-title">Total Day P&L (Aggregated)</div>
            <div id="totalPnl" class="hero-pnl">{disp_tot}</div>
            <div class="sub-grid">
                <div class="sub-box">
                    <div class="sub-label">Realized</div>
                    <div id="realizedVal" class="sub-val" style="color: {disp_real_color};">{disp_real}</div>
                </div>
                <div class="sub-box">
                    <div class="sub-label">Unrealized</div>
                    <div id="unrealizedVal" class="sub-val" style="color: {disp_unreal_color};">{disp_unreal}</div>
                </div>
                <div class="sub-box">
                    <div class="sub-label">Open Pos</div>
                    <div id="posVal" class="sub-val">{disp_pos}</div>
                </div>
            </div>
        </div>

        <div class="bots-grid">
            <div class="bot-card bot-beta">
                <div class="bot-head">
                    <span class="bot-name bot-name-beta">🤖 Betadesk</span>
                    <span id="betaBadge" class="bot-tag bot-tag-beta">LIVE</span>
                </div>
                <div id="betaPnl" class="bot-pnl bot-pnl-beta">{disp_beta_pnl}</div>
                <div class="bot-meta">
                    <span>Pos: <b id="betaPos">{disp_beta_pos}</b></span>
                    <span>Win: <b id="betaWin">{disp_beta_win}</b></span>
                </div>
            </div>

            <div class="bot-card bot-peak">
                <div class="bot-head">
                    <span class="bot-name bot-name-peak">⚡ Peak</span>
                    <span id="peakBadge" class="bot-tag bot-tag-peak">LIVE</span>
                </div>
                <div id="peakPnl" class="bot-pnl bot-pnl-peak">{disp_peak_pnl}</div>
                <div class="bot-meta">
                    <span>Pos: <b id="peakPos">{disp_peak_pos}</b></span>
                    <span>Win: <b id="peakWin">{disp_peak_win}</b></span>
                </div>
            </div>
        </div>
    </div>

    <script>
        const isSample = {'true' if sample else 'false'};
        function fmt(n) {{ return (n >= 0 ? "+$" : "-$") + Math.abs(n).toFixed(2); }}

        async function syncWidget() {{
            if (isSample) return;
            try {{
                const res = await fetch('/api/widget');
                if (!res.ok) return;
                const d = await res.json();
                
                const elTot = document.getElementById('totalPnl');
                if (d.title) {{
                    const match = d.title.match(/([+-]\\$[0-9,.]+)/);
                    if (match) {{
                        elTot.innerText = match[1];
                        const val = d.total_day_pnl ?? 0.0;
                        elTot.style.color = val >= 0 ? 'var(--emerald)' : 'var(--rose)';
                    }}
                }}
                if (d.realized_pnl !== undefined) {{
                    const el = document.getElementById('realizedVal');
                    el.innerText = fmt(d.realized_pnl);
                    el.style.color = d.realized_pnl >= 0 ? 'var(--emerald)' : 'var(--rose)';
                }}
                if (d.unrealized_pnl !== undefined) {{
                    const el = document.getElementById('unrealizedVal');
                    el.innerText = fmt(d.unrealized_pnl);
                    el.style.color = d.unrealized_pnl >= 0 ? 'var(--emerald)' : 'var(--rose)';
                }}
                if (d.open_positions_count !== undefined) {{
                    document.getElementById('posVal').innerText = d.open_positions_count + " Trades";
                    document.getElementById('betaPos').innerText = d.open_positions_count;
                }}
                if (d.total_day_pnl !== undefined) {{
                    const el = document.getElementById('betaPnl');
                    el.innerText = fmt(d.total_day_pnl);
                    el.style.color = d.total_day_pnl >= 0 ? 'var(--cyan)' : 'var(--rose)';
                }}
                if (d.win_rate !== undefined) {{
                    document.getElementById('betaWin').innerText = Math.round(d.win_rate) + "%";
                }}
                if (d.session) {{
                    document.getElementById('sessionText').innerText = d.session.replace(/^[●🌙\\s]+/, '');
                }}
            }} catch (err) {{}}
        }}

        setInterval(syncWidget, 15000);
        syncWidget();
    </script>
</body>
</html>"""


# =============================================================================
# [ADDED 2026-10-24]: Comprehensive Mobile PWA Application & Telemetry Endpoints
# ORIGINAL INTENT: widget.py only exposed a minimal 320px widget card (/widget) for Android home screen frames.
# REASON FOR CHANGE: User directive ("can we create a mobile app to see the latest bot details") - adds
# full-featured, installable Mobile PWA (/mobile) with live P&L, open positions, closed trades, scanner signals,
# system health, and safety controls, accessible securely via Cloudflare Tunnel.
# SAFE ROLLBACK: Remove lines below.
# -----------------------------------------------------------------------------
@widget_router.get("/manifest.json")
@widget_router.get("/mobile/manifest.json")
async def get_pwa_manifest():
    """Web App Manifest for 1-tap mobile home screen installation."""
    return {
        "name": "AlphaDesk Mobile",
        "short_name": "AlphaDesk",
        "description": "AlphaDesk Live Trading Bot Mobile Terminal",
        "start_url": "/mobile",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#030712",
        "theme_color": "#030712",
        "icons": [
            {
                "src": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0%25' y1='0%25' x2='100%25' y2='100%25'%3E%3Cstop offset='0%25' stop-color='%2310b981'/%3E%3Cstop offset='100%25' stop-color='%2306b6d4'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='512' height='512' rx='128' fill='%23030712'/%3E%3Cpath d='M96 352l96-128 96 64 128-160' stroke='url(%23g)' stroke-width='42' stroke-linecap='round' stroke-linejoin='round' fill='none'/%3E%3Ccircle cx='416' cy='128' r='28' fill='%2310b981'/%3E%3C/svg%3E",
                "sizes": "512x512",
                "type": "image/svg+xml",
                "purpose": "any maskable"
            }
        ]
    }


@widget_router.get("/api/mobile/state")
async def get_mobile_state(request: Request, response: Response, sample: bool = Query(False)) -> dict:
    """Comprehensive real-time telemetry state endpoint for Mobile PWA."""
    _apply_security_headers(response)

    if sample:
        return {
            "overview": {
                "day_pnl": 1248.50,
                "day_pnl_pct": 2.45,
                "realized_pnl": 850.00,
                "unrealized_pnl": 398.50,
                "equity": 52148.50,
                "cash": 38450.00,
                "buying_power": 115350.00,
                "drawdown_pct": 0.42,
                "today_trades_count": 5,
                "today_win_rate": 80.0,
                "lifetime_trades": 500,
                "lifetime_win_rate": 56.0,
                "open_positions_count": 3,
                "is_open": True,
                "session_text": "NYSE ACTIVE",
                "mode": "DEMO",
                "halted": False,
                "last_sync": datetime.now(NY_TZ).strftime("%H:%M:%S EST"),
            },
            "positions": [
                {
                    "symbol": "NVDA",
                    "side": "long",
                    "qty": 50,
                    "entry_price": 138.20,
                    "current_price": 142.50,
                    "market_value": 7125.00,
                    "unrealized_pnl": 215.00,
                    "unrealized_pnl_pct": 3.11,
                    "strategy": "Breakout",
                },
                {
                    "symbol": "TSLA",
                    "side": "long",
                    "qty": 40,
                    "entry_price": 218.40,
                    "current_price": 222.10,
                    "market_value": 8884.00,
                    "unrealized_pnl": 148.00,
                    "unrealized_pnl_pct": 1.69,
                    "strategy": "Momentum",
                },
                {
                    "symbol": "AMD",
                    "side": "long",
                    "qty": 65,
                    "entry_price": 156.10,
                    "current_price": 156.65,
                    "market_value": 10182.25,
                    "unrealized_pnl": 35.50,
                    "unrealized_pnl_pct": 0.35,
                    "strategy": "MeanReversion",
                },
            ],
            "trades": [
                {
                    "symbol": "AAPL",
                    "side": "long",
                    "qty": 60,
                    "entry_price": 230.10,
                    "exit_price": 234.50,
                    "pnl": 264.00,
                    "pnl_pct": 1.91,
                    "r_multiple": 1.8,
                    "entry_time": "10:14:20",
                    "exit_time": "11:02:15",
                    "duration_min": 48,
                    "strategy": "Breakout",
                    "exit_reason": "Take Profit Target Hit",
                },
                {
                    "symbol": "MSFT",
                    "side": "long",
                    "qty": 35,
                    "entry_price": 425.00,
                    "exit_price": 431.20,
                    "pnl": 217.00,
                    "pnl_pct": 1.46,
                    "r_multiple": 1.4,
                    "entry_time": "09:35:10",
                    "exit_time": "10:10:45",
                    "duration_min": 35,
                    "strategy": "Momentum",
                    "exit_reason": "Trailing Stop Locked",
                },
                {
                    "symbol": "META",
                    "side": "long",
                    "qty": 20,
                    "entry_price": 590.20,
                    "exit_price": 586.80,
                    "pnl": -68.00,
                    "pnl_pct": -0.58,
                    "r_multiple": -0.8,
                    "entry_time": "09:42:00",
                    "exit_time": "09:55:30",
                    "duration_min": 13,
                    "strategy": "Breakout",
                    "exit_reason": "Stop Loss Cut",
                },
            ],
            "insights": [
                {
                    "symbol": "NVDA",
                    "strategy": "Breakout",
                    "side": "long",
                    "confidence": 0.88,
                    "timestamp": "14:22:10 EST",
                    "details": "Consolidation break above 140.00 with 2.3x relative volume",
                },
                {
                    "symbol": "AMD",
                    "strategy": "MeanReversion",
                    "side": "long",
                    "confidence": 0.74,
                    "timestamp": "14:15:05 EST",
                    "details": "Oversold RSI bounce at VWAP support",
                },
            ],
            "watchlist": ["NVDA", "TSLA", "AMD", "AAPL", "MSFT", "META", "AMZN", "GOOGL"],
            "logs": [
                {"timestamp": "14:25:01", "level": "INFO", "message": "Scanner cycle completed (8 symbols evaluated)"},
                {"timestamp": "14:20:15", "level": "INFO", "message": "Trailing stop tightened on TSLA to 221.00"},
                {"timestamp": "14:10:02", "level": "INFO", "message": "Position filled: NVDA 50 shares @ 138.20"},
            ],
            "peak": {
                "online": True,
                "day_pnl": 428.50,
                "win_rate": 75.0,
                "positions_count": 2,
            }
        }

    engine = getattr(request.app.state, "engine", None)
    db = getattr(request.app.state, "db", None)

    # 1. Base overview & financials
    d = await _get_live_engine_data(engine)
    account = None
    if engine and getattr(engine, "broker", None):
        try:
            account = await engine.broker.account()
        except Exception:
            pass

    equity = float(account.equity if account else 0.0)
    cash = float(account.cash if account else 0.0)
    buying_power = float(account.buying_power if account else 0.0)
    day_pnl = d["day_pnl"]
    base_eq = (engine.portfolio.session_start_equity or equity or 1.0) if engine and getattr(engine, "portfolio", None) else 1.0
    day_pnl_pct = round(day_pnl / base_eq * 100.0, 2) if base_eq else 0.0
    drawdown_pct = round(engine.portfolio.drawdown_pct(equity), 2) if engine and getattr(engine, "portfolio", None) else 0.0
    stats = engine.portfolio.stats() if engine and getattr(engine, "portfolio", None) else {}
    
    # =============================================================================
    # [MODIFIED 2026-10-24]: Accurately isolate Today's session trades from Database lifetime trades
    # ORIGINAL INTENT: stats.get("total_trades") returned cumulative lifetime trades (500) from SQLite database.
    # REASON FOR CHANGE: User directive ("values doesnt look correct as today is holiday... says 500 trades") -
    # isolates trades closed strictly on today's date (NY_TZ) from all-time historical database records.
    # SAFE ROLLBACK: Restore total_trades = int(stats.get("total_trades") or 0).
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # total_trades = int(stats.get("total_trades") or 0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    lifetime_trades = int(stats.get("total_trades") or 0)
    lifetime_win_rate = float(stats.get("win_rate") or 0.0)
    
    all_trades = engine.portfolio.trades if engine and getattr(engine, "portfolio", None) else []
    today_ny = datetime.now(NY_TZ).date()
    today_trades_list = []
    historical_trades_list = []
    
    for t in reversed(all_trades):
        exit_dt = getattr(t, "exit_at", None)
        if exit_dt:
            t_date = exit_dt.astimezone(NY_TZ).date() if hasattr(exit_dt, "astimezone") else exit_dt.date()
            if t_date == today_ny:
                today_trades_list.append(t.model_dump(mode="json"))
            else:
                if len(historical_trades_list) < 25:
                    historical_trades_list.append(t.model_dump(mode="json"))

    day_trades_count = len(today_trades_list)
    day_wins = sum(1 for t in today_trades_list if float(t.get("pnl") or 0.0) > 0)
    day_win_rate = round(day_wins / day_trades_count * 100.0, 1) if day_trades_count > 0 else 0.0
    # =============================================================================

    mode = getattr(engine, "mode", "demo").upper() if engine else "DEMO"
    halted = (engine.status().get("state") == "halted") if engine else False

    overview = {
        "day_pnl": day_pnl,
        "day_pnl_pct": day_pnl_pct,
        "realized_pnl": d["realized_pnl"],
        "unrealized_pnl": d["unrealized_pnl"],
        "equity": equity,
        "cash": cash,
        "buying_power": buying_power,
        "drawdown_pct": drawdown_pct,
        "today_trades_count": day_trades_count,
        "today_win_rate": day_win_rate,
        "lifetime_trades": lifetime_trades,
        "lifetime_win_rate": lifetime_win_rate,
        "open_positions_count": d["open_positions_count"],
        "is_open": d["is_open"],
        "session_text": d["session_text"].replace("●", "").strip(),
        "mode": mode,
        "halted": halted,
        "last_sync": datetime.now(NY_TZ).strftime("%H:%M:%S EST"),
    }

    # 2. Live Positions
    positions_out = []
    if engine and getattr(engine, "broker", None):
        try:
            pos_list = await engine.broker.positions()
            for p in pos_list:
                payload = p.to_payload()
                lot = engine.portfolio._lots.get(p.symbol.upper()) if getattr(engine, "portfolio", None) else None
                if lot and getattr(lot, "strategy", None):
                    payload["strategy"] = lot.strategy
                positions_out.append(payload)
        except Exception:
            pass

    # 3. Closed Trades Today
    trades_out = {
        "today": today_trades_list,
        "history": historical_trades_list,
    }

    # 4. Insights / Model Signals
    insights_out = []
    if engine and getattr(engine, "insights", None):
        try:
            for i in engine.insights.recent(20):
                insights_out.append(i.model_dump(mode="json"))
        except Exception:
            pass

    # 5. Watchlist
    watchlist_out = []
    if engine and getattr(engine, "watchlist", None):
        watchlist_out = sorted(list(engine.watchlist))

    # 6. Live App Logs
    logs_out = []
    try:
        from app.core.logging import applog
        for e in applog.recent(25):
            logs_out.append(e.model_dump(mode="json"))
    except Exception:
        pass

    # 7. Query Betadesk-Peak (:8789) if running
    peak_out = {"online": False, "day_pnl": 0.0, "realized_pnl": 0.0, "unrealized_pnl": 0.0, "win_rate": 0.0, "positions_count": 0}
    try:
        async with httpx.AsyncClient() as client:
            r_metrics = await client.get("http://127.0.0.1:8789/api/metrics", timeout=0.8)
            if r_metrics.status_code == 200:
                m_data = r_metrics.json()
                stats = m_data.get("stats", {})
                peak_out["online"] = True
                peak_out["win_rate"] = float(stats.get("win_rate") or 0.0)
                realized = float(stats.get("day_realized_pnl") or stats.get("realized_pnl") or 0.0)
                peak_out["realized_pnl"] = realized

                # Query Peak positions and merge into positions list with badge
                r_pos = await client.get("http://127.0.0.1:8789/api/positions", timeout=0.8)
                unrealized = 0.0
                if r_pos.status_code == 200:
                    peak_pos = r_pos.json()
                    peak_out["positions_count"] = len(peak_pos)
                    unrealized = sum(float(p.get("unrealized_pnl") or 0.0) for p in peak_pos)
                    for p in peak_pos:
                        p_copy = dict(p)
                        p_copy["strategy"] = (p_copy.get("strategy") or "Peak") + " (⚡Peak)"
                        positions_out.append(p_copy)
                peak_out["unrealized_pnl"] = round(unrealized, 2)
                peak_out["day_pnl"] = round(realized + unrealized, 2)
            else:
                r_widget = await client.get("http://127.0.0.1:8789/api/widget", timeout=0.8)
                if r_widget.status_code == 200:
                    p_data = r_widget.json()
                    peak_out["online"] = True
                    peak_out["day_pnl"] = float(p_data.get("total_day_pnl") or 0.0)
                    peak_out["win_rate"] = float(p_data.get("win_rate") or 0.0)
                    peak_out["positions_count"] = int(p_data.get("open_positions_count") or 0)
    except Exception:
        pass

    return {
        "overview": overview,
        "positions": positions_out,
        "trades": trades_out,
        "insights": insights_out,
        "watchlist": watchlist_out,
        "logs": logs_out,
        "peak": peak_out,
    }


@widget_router.get("/mobile", response_class=HTMLResponse)
async def mobile_terminal_view(request: Request, response: Response, sample: bool = Query(False)) -> str:
    """Standalone, OLED Dark Mode Progressive Web App (PWA) Trading Terminal."""
    _apply_security_headers(response)
    sample_val = "true" if sample else "false"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="theme-color" content="#030712">
    <link rel="manifest" href="/mobile/manifest.json">
    <title>AlphaDesk Mobile</title>
    <style>
        :root {{
            --bg: #030712;
            --surface: rgba(17, 24, 39, 0.85);
            --surface-card: #0e1626;
            --surface-hover: #152238;
            --border: rgba(255, 255, 255, 0.08);
            --border-highlight: rgba(16, 185, 129, 0.3);
            --emerald: #10b981;
            --emerald-bg: rgba(16, 185, 129, 0.12);
            --rose: #f43f5e;
            --rose-bg: rgba(244, 63, 94, 0.12);
            --cyan: #06b6d4;
            --cyan-bg: rgba(6, 182, 212, 0.12);
            --purple: #a855f7;
            --purple-bg: rgba(168, 85, 247, 0.12);
            --amber: #f59e0b;
            --amber-bg: rgba(245, 158, 11, 0.12);
            --text-main: #f8fafc;
            --text-dim: #94a3b8;
            --text-muted: #64748b;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif; -webkit-tap-highlight-color: transparent; }}
        html, body {{
            background: #02040a;
            color: var(--text-main);
            min-height: 100vh;
            margin: 0;
            padding: 0;
            display: flex;
            justify-content: center;
            overflow-x: hidden;
        }}
        /* Unified Mobile Phone Frame for both Mobile & Desktop */
        .app-shell {{
            width: 100%;
            max-width: 440px;
            min-height: 100vh;
            background: var(--bg);
            position: relative;
            box-shadow: 0 0 60px rgba(0, 0, 0, 0.8);
            border-left: 1px solid rgba(255, 255, 255, 0.06);
            border-right: 1px solid rgba(255, 255, 255, 0.06);
            padding-bottom: 84px;
            display: flex;
            flex-direction: column;
            overflow-x: hidden;
        }}
        /* Ambient Top Lighting */
        .ambient-glow {{
            position: absolute;
            top: -100px;
            left: 50%;
            transform: translateX(-50%);
            width: 360px;
            height: 300px;
            background: radial-gradient(circle, rgba(16, 185, 129, 0.16) 0%, rgba(6, 182, 212, 0.05) 50%, transparent 70%);
            pointer-events: none;
            z-index: 0;
            transition: background 0.6s ease;
        }}
        .ambient-glow.neg {{
            background: radial-gradient(circle, rgba(244, 63, 94, 0.16) 0%, rgba(245, 158, 11, 0.05) 50%, transparent 70%);
        }}

        /* App Header - Locked inside Shell */
        .topbar {{
            position: sticky;
            top: 0;
            z-index: 100;
            width: 100%;
            background: rgba(3, 7, 18, 0.92);
            backdrop-filter: blur(20px);
            -webkit-backdrop-filter: blur(20px);
            border-bottom: 1px solid var(--border);
            padding: calc(env(safe-area-inset-top, 8px) + 8px) 14px 10px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .brand {{ display: flex; align-items: center; gap: 8px; }}
        .brand-icon {{
            width: 28px;
            height: 28px;
            border-radius: 8px;
            background: linear-gradient(135deg, #10b981 0%, #06b6d4 100%);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 14px;
        }}
        .brand-title {{ font-size: 13px; font-weight: 800; letter-spacing: 0.6px; text-transform: uppercase; color: var(--text-main); }}
        .header-actions {{ display: flex; align-items: center; gap: 6px; }}
        .session-pill {{
            font-size: 9px;
            font-weight: 800;
            padding: 3px 7px;
            border-radius: 999px;
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid var(--border);
            color: var(--text-dim);
            display: flex;
            align-items: center;
            gap: 4px;
        }}
        .session-pill.open {{
            background: var(--emerald-bg);
            border-color: rgba(16, 185, 129, 0.35);
            color: #34d399;
        }}
        .beacon {{ width: 5px; height: 5px; border-radius: 50%; background: var(--text-muted); }}
        .session-pill.open .beacon {{
            background: #34d399;
            box-shadow: 0 0 6px #34d399;
            animation: pulse 1.8s infinite;
        }}
        @keyframes pulse {{
            0%, 100% {{ transform: scale(1); opacity: 1; }}
            50% {{ transform: scale(0.8); opacity: 0.4; }}
        }}
        .toggle-btn {{
            background: rgba(56, 189, 248, 0.1);
            border: 1px solid rgba(56, 189, 248, 0.3);
            color: #38bdf8;
            font-size: 9px;
            font-weight: 800;
            padding: 4px 7px;
            border-radius: 6px;
            cursor: pointer;
        }}
        .refresh-btn {{
            background: rgba(255, 255, 255, 0.06);
            border: 1px solid var(--border);
            color: var(--text-dim);
            width: 26px;
            height: 26px;
            border-radius: 6px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            font-size: 13px;
        }}
        .refresh-btn:active {{ transform: scale(0.9); }}

        /* Main View Container */
        .content {{
            position: relative;
            z-index: 10;
            width: 100%;
            padding: 12px 14px;
            flex: 1;
        }}

        /* Tab Pages */
        .tab-page {{ display: none; }}
        .tab-page.active {{ display: block; animation: fadeIn 0.2s ease-out; }}
        @keyframes fadeIn {{ from {{ opacity: 0; transform: translateY(4px); }} to {{ opacity: 1; transform: translateY(0); }} }}

        /* HERO CARD */
        .hero-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 18px;
            padding: 16px 14px 12px;
            margin-bottom: 10px;
            text-align: center;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.4);
            position: relative;
            overflow: hidden;
        }}
        .hero-title {{
            font-size: 9.5px;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 1.2px;
            color: var(--text-muted);
            margin-bottom: 3px;
        }}
        .hero-pnl {{
            font-size: clamp(28px, 8.5vw, 36px);
            font-weight: 900;
            letter-spacing: -0.8px;
            line-height: 1.1;
            margin-bottom: 10px;
            font-variant-numeric: tabular-nums;
        }}
        .pos {{ color: #34d399; }}
        .neg {{ color: #fb7185; }}
        .zero {{ color: var(--text-dim); }}
        
        .pnl-strip {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 6px;
            padding-top: 8px;
            border-top: 1px solid rgba(255, 255, 255, 0.05);
        }}
        .pnl-box {{
            background: rgba(0, 0, 0, 0.35);
            border-radius: 8px;
            padding: 6px 4px;
            min-width: 0;
            overflow: hidden;
        }}
        .pnl-box-lbl {{ font-size: 8px; color: var(--text-muted); text-transform: uppercase; font-weight: 700; margin-bottom: 2px; }}
        .pnl-box-val {{ font-size: clamp(10px, 3.2vw, 11.5px); font-weight: 800; font-variant-numeric: tabular-nums; white-space: nowrap; }}

        /* Quick Account Stats Grid */
        .grid-2 {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 8px;
            margin-bottom: 10px;
        }}
        .stat-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 10px 12px;
        }}
        .stat-lbl {{ font-size: 9px; color: var(--text-muted); text-transform: uppercase; font-weight: 700; margin-bottom: 3px; }}
        .stat-val {{ font-size: clamp(13px, 4vw, 15px); font-weight: 800; font-variant-numeric: tabular-nums; }}

        /* Multi-Bot Split */
        .bots-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 10px 12px;
            margin-bottom: 10px;
        }}
        .sec-head {{
            font-size: 9.5px;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 0.8px;
            color: var(--text-muted);
            margin-bottom: 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .bot-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 7px 0;
            border-bottom: 1px solid rgba(255, 255, 255, 0.04);
        }}
        .bot-row:last-child {{ border-bottom: none; padding-bottom: 0; }}
        .bot-left {{ display: flex; align-items: center; gap: 8px; }}
        .bot-avatar {{ width: 22px; height: 22px; border-radius: 6px; display: flex; align-items: center; justify-content: center; font-size: 11px; }}
        .bot-avatar-beta {{ background: var(--cyan-bg); border: 1px solid rgba(6, 182, 212, 0.3); color: var(--cyan); }}
        .bot-avatar-peak {{ background: var(--purple-bg); border: 1px solid rgba(168, 85, 247, 0.3); color: var(--purple); }}
        .bot-title {{ font-size: 11.5px; font-weight: 800; }}
        .bot-sub {{ font-size: 8.5px; color: var(--text-muted); }}

        /* Positions Tab */
        .pos-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 10px 12px;
            margin-bottom: 8px;
        }}
        .pos-top {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 6px;
        }}
        .pos-sym-group {{ display: flex; align-items: center; gap: 6px; }}
        .pos-sym {{ font-size: 15px; font-weight: 900; letter-spacing: 0.5px; }}
        .badge-side {{
            font-size: 8px;
            font-weight: 800;
            padding: 2px 5px;
            border-radius: 4px;
            text-transform: uppercase;
        }}
        .badge-long {{ background: var(--emerald-bg); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); }}
        .badge-short {{ background: var(--rose-bg); color: #fb7185; border: 1px solid rgba(244, 63, 94, 0.3); }}
        .badge-strat {{
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid var(--border);
            color: var(--text-dim);
            font-size: 8px;
            font-weight: 700;
            padding: 2px 5px;
            border-radius: 4px;
        }}
        .pos-pnl-main {{ font-size: 15px; font-weight: 900; font-variant-numeric: tabular-nums; }}
        .pos-meta-grid {{
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 4px;
            padding-top: 6px;
            border-top: 1px solid rgba(255, 255, 255, 0.04);
            font-size: 9px;
            color: var(--text-muted);
        }}
        .pos-meta-grid b {{ color: var(--text-dim); font-weight: 700; }}

        /* =============================================================================
        [MODIFIED 2026-10-24]: Trade Card flexbox geometry & word wrap protection
        ORIGINAL INTENT: Basic horizontal space-between layout for trades.
        REASON FOR CHANGE: Long exit reason text or unescaped math expressions caused flex blowout.
        SAFE ROLLBACK: The original styles are preserved below as comments.
        -----------------------------------------------------------------------------
        [PREVIOUS CODE - PRESERVED]:
        .trade-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 9px 11px;
            margin-bottom: 6px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .trade-left {{ display: flex; flex-direction: column; gap: 2px; }}
        .trade-sym-row {{ display: flex; align-items: center; gap: 6px; }}
        .trade-sym {{ font-size: 12.5px; font-weight: 800; }}
        .trade-sub {{ font-size: 8.5px; color: var(--text-muted); }}
        .trade-right {{ text-align: right; }}
        .trade-pnl {{ font-size: 13px; font-weight: 900; font-variant-numeric: tabular-nums; }}
        .trade-r {{ font-size: 9px; font-weight: 800; }}
        -----------------------------------------------------------------------------
        [NEW CODE]: */
        .trade-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 10px 12px;
            margin-bottom: 8px;
            display: flex;
            flex-direction: column;
            gap: 6px;
            width: 100%;
            box-sizing: border-box;
        }}
        .trade-top {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            min-height: 24px;
        }}
        .trade-sym-group {{
            display: flex;
            align-items: center;
            gap: 6px;
            flex-wrap: wrap;
        }}
        .trade-sym {{ font-size: 14px; font-weight: 900; letter-spacing: 0.3px; }}
        .trade-pnl-group {{
            display: flex;
            align-items: baseline;
            gap: 6px;
            text-align: right;
        }}
        .trade-pnl {{ font-size: 14px; font-weight: 900; font-variant-numeric: tabular-nums; }}
        .trade-r {{ font-size: 9.5px; font-weight: 800; }}
        .trade-bottom {{
            padding-top: 6px;
            border-top: 1px solid rgba(255, 255, 255, 0.04);
            display: flex;
            flex-direction: column;
            gap: 3px;
        }}
        .trade-reason {{
            font-size: 9px;
            color: var(--text-dim);
            line-height: 1.35;
            word-break: break-word;
        }}
        .trade-meta {{
            font-size: 8px;
            color: var(--text-muted);
            font-weight: 600;
        }}
        /* ============================================================================= */

        /* Insights & Scanner */
        .insight-card {{
            background: var(--surface-card);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 9px 11px;
            margin-bottom: 6px;
        }}
        .insight-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 3px; }}
        .insight-sym {{ font-size: 12px; font-weight: 800; }}
        .insight-score {{ font-size: 8.5px; font-weight: 800; padding: 2px 5px; border-radius: 4px; background: var(--cyan-bg); color: var(--cyan); border: 1px solid rgba(6, 182, 212, 0.3); }}
        .insight-body {{ font-size: 9.5px; color: var(--text-dim); line-height: 1.3; }}

        .watchlist-cloud {{
            display: flex;
            flex-wrap: wrap;
            gap: 5px;
            margin-bottom: 10px;
        }}
        .watch-pill {{
            font-size: 9.5px;
            font-weight: 800;
            padding: 3px 7px;
            border-radius: 6px;
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid var(--border);
            color: var(--text-main);
        }}

        /* Logs Console */
        .log-box {{
            background: #020408;
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 8px 10px;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-size: 9px;
            max-height: 250px;
            overflow-y: auto;
            color: #94a3b8;
            line-height: 1.35;
        }}
        .log-entry {{ margin-bottom: 3px; }}
        .log-ts {{ color: var(--text-muted); margin-right: 4px; }}
        .log-info {{ color: #38bdf8; }}
        .log-warn {{ color: #fbbf24; }}
        .log-err {{ color: #f87171; }}

        /* Bottom Navigation Bar - Locked & Centered */
        .nav-bar {{
            position: fixed;
            bottom: 0;
            left: 50%;
            transform: translateX(-50%);
            width: 100%;
            max-width: 440px;
            z-index: 100;
            background: rgba(3, 7, 18, 0.95);
            backdrop-filter: blur(24px);
            -webkit-backdrop-filter: blur(24px);
            border-top: 1px solid var(--border);
            border-left: 1px solid rgba(255, 255, 255, 0.06);
            border-right: 1px solid rgba(255, 255, 255, 0.06);
            display: grid;
            grid-template-columns: repeat(5, 1fr);
            padding: 8px 2px calc(env(safe-area-inset-bottom, 8px) + 6px);
            box-sizing: border-box;
        }}
        .nav-item {{
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            gap: 2px;
            color: var(--text-muted);
            cursor: pointer;
            padding: 3px 0;
            position: relative;
            min-width: 0;
        }}
        .nav-item.active {{ color: var(--emerald); }}
        .nav-icon {{ font-size: 15px; }}
        .nav-label {{ font-size: 8px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.2px; }}
        .nav-badge {{
            position: absolute;
            top: 1px;
            right: calc(50% - 15px);
            background: var(--rose);
            color: white;
            font-size: 7.5px;
            font-weight: 900;
            padding: 1px 4px;
            border-radius: 999px;
            display: none;
        }}
    </style>
</head>
<body>
    <div class="app-shell">
        <div id="ambientGlow" class="ambient-glow"></div>

        <!-- Sticky Header -->
        <header class="topbar">
            <div class="brand">
                <div class="brand-icon">⚡</div>
                <div class="brand-title">AlphaDesk</div>
            </div>
            <div class="header-actions">
                <button id="toggleModeBtn" class="toggle-btn" onclick="toggleSample()">Preview</button>
                <div id="sessionPill" class="session-pill">
                    <span class="beacon"></span>
                    <span id="sessionText">CONNECTING</span>
                </div>
                <button class="refresh-btn" onclick="syncData()">↻</button>
            </div>
        </header>

        <!-- Main Container -->
        <main class="content">
            <!-- 1. OVERVIEW TAB -->
            <section id="tabOverview" class="tab-page active">
                <div class="hero-card">
                    <div class="hero-title">Net Daily P&L (Aggregated)</div>
                    <div id="heroPnl" class="hero-pnl zero">$0.00</div>
                    <div class="pnl-strip">
                        <div class="pnl-box">
                            <div class="pnl-box-lbl">Realized</div>
                            <div id="realizedPnl" class="pnl-box-val zero">$0.00</div>
                        </div>
                        <div class="pnl-box">
                            <div class="pnl-box-lbl">Unrealized</div>
                            <div id="unrealizedPnl" class="pnl-box-val zero">$0.00</div>
                        </div>
                        <div class="pnl-box">
                            <div class="pnl-box-lbl">Return</div>
                            <div id="returnPct" class="pnl-box-val zero">0.00%</div>
                        </div>
                    </div>
                </div>

                <div class="grid-2">
                    <div class="stat-card">
                        <div class="stat-lbl">Account Equity</div>
                        <div id="equityVal" class="stat-val">$0.00</div>
                    </div>
                    <div class="stat-card">
                        <div class="stat-lbl">Buying Power</div>
                        <div id="buyingPowerVal" class="stat-val">$0.00</div>
                    </div>
                    <div class="stat-card">
                        <div class="stat-lbl">Today's Trades</div>
                        <div id="todayTradesVal" class="stat-val">0 trades</div>
                        <div id="todayTradesSub" style="font-size: 8.5px; color: var(--text-muted); margin-top: 2px;">Market Closed</div>
                    </div>
                    <div class="stat-card">
                        <div class="stat-lbl">Max Drawdown</div>
                        <div id="drawdownVal" class="stat-val">0.00%</div>
                        <div id="lifetimeWinSub" style="font-size: 8.5px; color: var(--text-muted); margin-top: 2px;">Lifetime: 56% (500 tr)</div>
                    </div>
                </div>

                <div class="bots-card">
                    <div class="sec-head">
                        <span>Bot Telemetry</span>
                        <span id="syncTime" style="font-size: 8px; color: var(--text-muted);">Syncing...</span>
                    </div>
                    <div class="bot-row">
                        <div class="bot-left">
                            <div class="bot-avatar bot-avatar-beta">🤖</div>
                            <div>
                                <div class="bot-title">Betadesk</div>
                                <div id="betaMeta" class="bot-sub">Port 8788 • Active</div>
                            </div>
                        </div>
                        <div style="text-align: right;">
                            <div id="betaPnl" class="bot-title zero">$0.00</div>
                            <div id="betaTrades" class="bot-sub">0 trades</div>
                        </div>
                    </div>
                    <div class="bot-row">
                        <div class="bot-left">
                            <div class="bot-avatar bot-avatar-peak">⚡</div>
                            <div>
                                <div class="bot-title">Betadesk-Peak</div>
                                <div id="peakMeta" class="bot-sub">Port 8789 • Scanning</div>
                            </div>
                        </div>
                        <div style="text-align: right;">
                            <div id="peakPnl" class="bot-title zero">$0.00</div>
                            <div id="peakTrades" class="bot-sub">0 pos</div>
                        </div>
                    </div>
                </div>
            </section>

        <!-- 2. POSITIONS TAB -->
        <section id="tabPositions" class="tab-page">
            <div class="sec-head">
                <span>Active Open Positions</span>
                <span id="posCountHeader" style="font-size: 9px; color: var(--text-dim);">0 Open</span>
            </div>
            <div id="positionsList">
                <div style="text-align: center; padding: 30px 10px; color: var(--text-muted); font-size: 11px;">
                    No open positions right now. Bots are scanning.
                </div>
            </div>
        </section>

        <!-- 3. TRADES TAB -->
        <section id="tabTrades" class="tab-page">
            <div class="sec-head">
                <span>Today's Closed Trades</span>
                <span id="tradeCountHeader" style="font-size: 9px; color: var(--text-dim);">0 Trades</span>
            </div>
            <div id="tradesList">
                <div style="text-align: center; padding: 30px 10px; color: var(--text-muted); font-size: 11px;">
                    No closed trades recorded today yet.
                </div>
            </div>
        </section>

        <!-- 4. SCANNER & SIGNALS TAB -->
        <section id="tabScanner" class="tab-page">
            <div class="sec-head">Active Watchlist</div>
            <div id="watchlistCloud" class="watchlist-cloud">
                <span class="watch-pill">SCANNING...</span>
            </div>

            <div class="sec-head" style="margin-top: 14px;">Latest Model Signals</div>
            <div id="insightsList">
                <div style="text-align: center; padding: 20px 10px; color: var(--text-muted); font-size: 11px;">
                    Awaiting next ML scanner cycle...
                </div>
            </div>
        </section>

        <!-- 5. SYSTEM & CONTROLS TAB -->
        <section id="tabSystem" class="tab-page">
            <div class="sec-head">Engine Health</div>
            <div class="stat-card" style="margin-bottom: 10px;">
                <div style="display: flex; justify-content: space-between; margin-bottom: 6px;">
                    <span style="font-size: 10px; color: var(--text-muted);">Trading Mode</span>
                    <span id="engineMode" style="font-size: 10px; font-weight: 800; color: #38bdf8;">DEMO</span>
                </div>
                <div style="display: flex; justify-content: space-between; margin-bottom: 6px;">
                    <span style="font-size: 10px; color: var(--text-muted);">Risk Engine State</span>
                    <span id="haltStatus" style="font-size: 10px; font-weight: 800; color: #34d399;">NOMINAL (UNHALTED)</span>
                </div>
                <div style="display: flex; justify-content: space-between;">
                    <span style="font-size: 10px; color: var(--text-muted);">Broker Link</span>
                    <span style="font-size: 10px; font-weight: 800; color: var(--text-main);">Alpaca Markets</span>
                </div>
            </div>

            <div class="sec-head" style="margin-top: 12px;">Live Execution Logs</div>
            <div id="logConsole" class="log-box">
                <div class="log-entry"><span class="log-ts">[BOOT]</span> Initializing mobile log stream...</div>
            </div>
        </section>
    </main>

    <!-- Bottom Navigation Bar -->
    <nav class="nav-bar">
        <div class="nav-item active" onclick="switchTab('tabOverview', this)">
            <span class="nav-icon">📊</span>
            <span class="nav-label">Overview</span>
        </div>
        <div class="nav-item" onclick="switchTab('tabPositions', this)">
            <span class="nav-icon">💼</span>
            <span class="nav-label">Positions</span>
            <span id="navPosBadge" class="nav-badge">0</span>
        </div>
        <div class="nav-item" onclick="switchTab('tabTrades', this)">
            <span class="nav-icon">📈</span>
            <span class="nav-label">Trades</span>
        </div>
        <div class="nav-item" onclick="switchTab('tabScanner', this)">
            <span class="nav-icon">🎯</span>
            <span class="nav-label">Scanner</span>
        </div>
        <div class="nav-item" onclick="switchTab('tabSystem', this)">
            <span class="nav-icon">⚙️</span>
            <span class="nav-label">System</span>
        </div>
    </nav>
    </div> <!-- end app-shell -->

    <script>
        let isSample = {sample_val};

        function toggleSample() {{
            isSample = !isSample;
            const btn = document.getElementById('toggleModeBtn');
            if (btn) {{
                btn.innerText = isSample ? "Live" : "Preview";
                btn.style.color = isSample ? "#34d399" : "#38bdf8";
                btn.style.borderColor = isSample ? "rgba(52, 211, 153, 0.4)" : "rgba(56, 189, 248, 0.3)";
            }}
            syncData();
        }}

        function switchTab(tabId, el) {{
            document.querySelectorAll('.tab-page').forEach(p => p.classList.remove('active'));
            document.querySelectorAll('.nav-item').forEach(i => i.classList.remove('active'));
            document.getElementById(tabId).classList.add('active');
            el.classList.add('active');
            window.scrollTo({{ top: 0, behavior: 'smooth' }});
        }}

        function esc(str) {{
            if (!str) return '';
            return String(str)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#039;');
        }}

        function fmt(n) {{
            const sign = n > 0 ? "+$" : (n < 0 ? "-$" : "$");
            return sign + Math.abs(n).toLocaleString('en-US', {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
        }}

        function getCls(n) {{
            if (n > 0.001) return 'pos';
            if (n < -0.001) return 'neg';
            return 'zero';
        }}

        async function syncData() {{
            try {{
                const url = isSample ? '/api/mobile/state?sample=true' : '/api/mobile/state';
                const res = await fetch(url);
                if (!res.ok) throw new Error('API error');
                const d = await res.json();
                renderState(d);
            }} catch (err) {{
                document.getElementById('sessionText').innerText = 'OFFLINE';
                document.getElementById('sessionPill').classList.remove('open');
            }}
        }}

        function renderState(d) {{
            const ov = d.overview || {{}};
            const peak = d.peak || {{}};
            const betaPnl = ov.day_pnl || 0.0;
            const peakPnl = peak.online ? (peak.day_pnl || 0.0) : 0.0;
            const aggPnl = betaPnl + peakPnl;
            const cls = getCls(aggPnl);

            // Hero P&L (Aggregated across both bots)
            const hero = document.getElementById('heroPnl');
            hero.innerText = fmt(aggPnl);
            hero.className = 'hero-pnl ' + cls;

            const ambient = document.getElementById('ambientGlow');
            ambient.className = aggPnl < -0.001 ? 'ambient-glow neg' : 'ambient-glow';

            // P&L Strip (Aggregated)
            const aggReal = (ov.realized_pnl || 0) + (peak.online ? (peak.realized_pnl || 0) : 0);
            const aggUnreal = (ov.unrealized_pnl || 0) + (peak.online ? (peak.unrealized_pnl || 0) : 0);
            const elReal = document.getElementById('realizedPnl');
            elReal.innerText = fmt(aggReal);
            elReal.className = 'pnl-box-val ' + getCls(aggReal);

            const elUnreal = document.getElementById('unrealizedPnl');
            elUnreal.innerText = fmt(aggUnreal);
            elUnreal.className = 'pnl-box-val ' + getCls(aggUnreal);

            const elRet = document.getElementById('returnPct');
            const retSign = ov.day_pnl_pct >= 0 ? "+" : "";
            elRet.innerText = retSign + (ov.day_pnl_pct || 0).toFixed(2) + '%';
            elRet.className = 'pnl-box-val ' + getCls(ov.day_pnl_pct || 0);

            // Session
            const sPill = document.getElementById('sessionPill');
            const sText = document.getElementById('sessionText');
            if (ov.is_open) {{
                sPill.classList.add('open');
                sText.innerText = 'NYSE ACTIVE';
            }} else {{
                sPill.classList.remove('open');
                sText.innerText = (ov.session_text || 'MARKET CLOSED').toUpperCase();
            }}

            // Stats
            document.getElementById('equityVal').innerText = '$' + (ov.equity || 0).toLocaleString('en-US', {{ minimumFractionDigits: 2 }});
            document.getElementById('buyingPowerVal').innerText = '$' + (ov.buying_power || 0).toLocaleString('en-US', {{ minimumFractionDigits: 2 }});
            
            const dayTrades = ov.today_trades_count !== undefined ? ov.today_trades_count : 0;
            const dayWin = ov.today_win_rate || 0;
            document.getElementById('todayTradesVal').innerText = dayTrades > 0 ? `${{dayTrades}} trades` : '0 trades';
            const elTodaySub = document.getElementById('todayTradesSub');
            if (elTodaySub) {{
                elTodaySub.innerText = dayTrades > 0 ? `${{dayWin}}% win rate today` : (ov.is_open ? 'No trades today' : 'Market Closed');
            }}
            
            const dd = ov.drawdown_pct || 0;
            const elDd = document.getElementById('drawdownVal');
            if (elDd) elDd.innerText = dd.toFixed(2) + '%';

            const lifeTrades = ov.lifetime_trades !== undefined ? ov.lifetime_trades : (ov.total_trades || 0);
            const lifeWin = Math.round(ov.lifetime_win_rate !== undefined ? ov.lifetime_win_rate : (ov.win_rate || 0));
            const elLifeSub = document.getElementById('lifetimeWinSub');
            if (elLifeSub) elLifeSub.innerText = `Lifetime: ${{lifeWin}}% (${{lifeTrades}} tr)`;

            // Bots
            const betaP = document.getElementById('betaPnl');
            betaP.innerText = fmt(pnl);
            betaP.className = 'bot-title ' + cls;
            document.getElementById('betaTrades').innerText = (ov.open_positions_count || 0) + ' pos • ' + (dayTrades > 0 ? dayTrades + ' today' : '0 trades today');

            const peak = d.peak || {{}};
            const peakP = document.getElementById('peakPnl');
            if (peak.online) {{
                peakP.innerText = fmt(peak.day_pnl || 0);
                peakP.className = 'bot-title ' + getCls(peak.day_pnl || 0);
                document.getElementById('peakTrades').innerText = (peak.positions_count || 0) + ' pos • ' + Math.round(peak.win_rate || 0) + '% win';
                document.getElementById('peakMeta').innerText = 'Port 8789 • Online';
            }} else {{
                peakP.innerText = 'Offline';
                peakP.className = 'bot-title zero';
                document.getElementById('peakMeta').innerText = 'Port 8789 • Idle';
            }}

            document.getElementById('syncTime').innerText = ov.last_sync || 'Just now';

            // Positions
            const posList = d.positions || [];
            const posBadge = document.getElementById('navPosBadge');
            if (posList.length > 0) {{
                posBadge.style.display = 'block';
                posBadge.innerText = posList.length;
            }} else {{
                posBadge.style.display = 'none';
            }}
            document.getElementById('posCountHeader').innerText = posList.length + ' Open';

            const posCont = document.getElementById('positionsList');
            if (posList.length === 0) {{
                posCont.innerHTML = '<div style="text-align: center; padding: 30px 10px; color: var(--text-muted); font-size: 11px;">No open positions right now. Bots are scanning.</div>';
            }} else {{
                posCont.innerHTML = posList.map(p => {{
                    const uPnl = p.unrealized_pnl || 0;
                    const uCls = getCls(uPnl);
                    const sideCls = (p.side || '').toLowerCase() === 'short' ? 'badge-short' : 'badge-long';
                    return `
                        <div class="pos-card">
                            <div class="pos-top">
                                <div class="pos-sym-group">
                                    <span class="pos-sym">${{p.symbol}}</span>
                                    <span class="badge-side ${{sideCls}}">${{p.side || 'LONG'}}</span>
                                    ${{p.strategy ? `<span class="badge-strat">${{p.strategy}}</span>` : ''}}
                                </div>
                                <div class="pos-pnl-main ${{uCls}}">${{fmt(uPnl)}}</div>
                            </div>
                            <div class="pos-meta-grid">
                                <div>Shares: <b>${{p.qty}}</b></div>
                                <div>Entry: <b>$${{Number(p.entry_price || 0).toFixed(2)}}</b></div>
                                <div>Mark: <b>$${{Number(p.current_price || p.entry_price || 0).toFixed(2)}}</b></div>
                            </div>
                        </div>
                    `;
                }}).join('');
            }}

            // Trades
            const trData = d.trades || {{}};
            const trToday = Array.isArray(trData) ? trData : (trData.today || []);
            const trHist = trData.history || [];
            
            document.getElementById('tradeCountHeader').innerText = trToday.length + ' Today';
            const trCont = document.getElementById('tradesList');
            
            // =============================================================================
            // [MODIFIED 2026-10-24]: HTML-escape trade reasons and log messages
            // ORIGINAL INTENT: Render trade card directly via template literal.
            // REASON FOR CHANGE: Mathematical expressions in trade reasons (e.g. "EMA9<EMA20")
            // triggered the browser's HTML parser to treat "<EMA20" as an unclosed HTML tag,
            // corrupting DOM nesting and causing sibling cards (TGT, DAL) to render inside UAL's card.
            // SAFE ROLLBACK: The original renderTrade function is preserved below as comments.
            // -----------------------------------------------------------------------------
            // [PREVIOUS CODE - PRESERVED]:
            // function renderTrade(t) {{
            //     const tPnl = t.pnl || 0;
            //     const tCls = getCls(tPnl);
            //     const rText = t.r_multiple !== undefined ? `${{t.r_multiple >= 0 ? '+' : ''}}${{Number(t.r_multiple).toFixed(1)}}R` : '';
            //     return `
            //         <div class="trade-card">
            //             <div class="trade-left">
            //                 <div class="trade-sym-row">
            //                     <span class="trade-sym">${{t.symbol}}</span>
            //                     <span style="font-size: 8.5px; color: var(--text-muted);">${{t.side ? t.side.toUpperCase() : ''}} ${{t.qty || ''}}</span>
            //                     ${{t.strategy ? `<span class="badge-strat">${{t.strategy}}</span>` : ''}}
            //                 </div>
            //                 <div class="trade-sub">${{t.exit_reason || 'Closed'}} • ${{t.duration_min ? t.duration_min + 'm hold' : (t.exit_time || '')}}</div>
            //             </div>
            //             <div class="trade-right">
            //                 <div class="trade-pnl ${{tCls}}">${{fmt(tPnl)}}</div>
            //                 <div class="trade-r ${{tCls}}">${{rText}}</div>
            //             </div>
            //         </div>
            //     `;
            // }}
            // -----------------------------------------------------------------------------
            // [NEW CODE]:
            function renderTrade(t) {{
                const tPnl = t.pnl || 0;
                const tCls = getCls(tPnl);
                const rText = t.r_multiple !== undefined ? `${{t.r_multiple >= 0 ? '+' : ''}}${{Number(t.r_multiple).toFixed(1)}}R` : '';
                const sym = esc(t.symbol);
                const rawSide = (t.side || 'long').toLowerCase();
                const sideCls = rawSide === 'short' ? 'badge-short' : 'badge-long';
                const sideText = (t.side ? esc(t.side.toUpperCase()) : 'LONG') + (t.qty ? ` ${{esc(t.qty)}}` : '');
                const strat = t.strategy ? esc(t.strategy) : '';
                const reason = t.exit_reason ? esc(t.exit_reason) : 'Closed trade';
                const timeInfo = t.duration_min ? `${{esc(t.duration_min)}}m hold` : (t.exit_time ? esc(t.exit_time) : '');
                return `
                    <div class="trade-card">
                        <div class="trade-top">
                            <div class="trade-sym-group">
                                <span class="trade-sym">${{sym}}</span>
                                <span class="badge-side ${{sideCls}}">${{sideText}}</span>
                                ${{strat ? `<span class="badge-strat">${{strat}}</span>` : ''}}
                            </div>
                            <div class="trade-pnl-group">
                                <span class="trade-pnl ${{tCls}}">${{fmt(tPnl)}}</span>
                                ${{rText ? `<span class="trade-r ${{tCls}}">${{rText}}</span>` : ''}}
                            </div>
                        </div>
                        <div class="trade-bottom">
                            <div class="trade-reason">${{reason}}</div>
                            ${{timeInfo ? `<div class="trade-meta">⏱ ${{timeInfo}}</div>` : ''}}
                        </div>
                    </div>
                `;
            }}
            // =============================================================================

            let tradesHtml = '';
            if (trToday.length === 0) {{
                tradesHtml += '<div style="text-align: center; padding: 24px 10px; color: var(--text-muted); font-size: 11px;">No trades executed today (Weekend / Market Closed)</div>';
            }} else {{
                tradesHtml += trToday.map(t => renderTrade(t)).join('');
            }}

            if (trHist.length > 0) {{
                tradesHtml += `<div class="sec-head" style="margin: 16px 0 8px 0;">Recent Trade History (${{lifeTrades}} Recorded)</div>`;
                tradesHtml += trHist.map(t => renderTrade(t)).join('');
            }}
            trCont.innerHTML = tradesHtml;

            // Watchlist
            const wList = d.watchlist || [];
            const wCont = document.getElementById('watchlistCloud');
            if (wList.length > 0) {{
                wCont.innerHTML = wList.map(s => `<span class="watch-pill">${{esc(s)}}</span>`).join('');
            }}

            // Insights
            const insList = d.insights || [];
            const insCont = document.getElementById('insightsList');
            if (insList.length === 0) {{
                insCont.innerHTML = '<div style="text-align: center; padding: 20px 10px; color: var(--text-muted); font-size: 11px;">Awaiting next ML scanner cycle...</div>';
            }} else {{
                insCont.innerHTML = insList.map(i => {{
                    const conf = i.confidence || i.score || 0;
                    const confPct = Math.round(conf * 100);
                    return `
                        <div class="insight-card">
                            <div class="insight-head">
                                <span class="insight-sym">${{esc(i.symbol)}} <span style="font-size: 9px; color: var(--text-muted);">(${{esc(i.strategy || 'Model')}})</span></span>
                                <span class="insight-score">${{confPct}}% Conf</span>
                            </div>
                            <div class="insight-body">${{esc(i.details || i.reason || 'Momentum breakout criteria matched.')}}</div>
                        </div>
                    `;
                }}).join('');
            }}

            // System
            document.getElementById('engineMode').innerText = (ov.mode || 'DEMO').toUpperCase();
            const hStatus = document.getElementById('haltStatus');
            if (ov.halted) {{
                hStatus.innerText = 'HALTED (KILL SWITCH ACTIVE)';
                hStatus.style.color = '#f43f5e';
            }} else {{
                hStatus.innerText = 'NOMINAL (RUNNING)';
                hStatus.style.color = '#34d399';
            }}

            // Logs
            const logList = d.logs || [];
            const logBox = document.getElementById('logConsole');
            if (logList.length > 0) {{
                logBox.innerHTML = logList.map(l => {{
                    const lvlCls = l.level === 'ERROR' ? 'log-err' : (l.level === 'WARNING' ? 'log-warn' : 'log-info');
                    return `<div class="log-entry"><span class="log-ts">[${{esc(l.timestamp || '')}}]</span> <span class="${{lvlCls}}">${{esc(l.level || 'INFO')}}:</span> ${{esc(l.message || '')}}</div>`;
                }}).join('');
            }}
        }}

        setInterval(syncData, 3500);
        syncData();
    </script>
</body>
</html>"""
