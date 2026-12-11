"""
P&L Live Hub & Mobile Streamer for Betadesk (:8742) and Betadesk-Peak (:8789)
Aggregates live performance and pushes Lock Screen Live Tile + Home Screen Tile.
Market-aware: Runs active streaming only during 9:00 AM - 4:30 PM ET (Mon-Fri).

Security: binds 127.0.0.1 by default. To expose on LAN set PNL_HUB_HOST
(and PNL_HUB_TOKEN -- required for /api/force-update and /api/test-tile
whenever the bind host is not loopback). Env overrides: PNL_HUB_HOST,
PNL_HUB_PORT, PNL_HUB_TOKEN, PNL_HUB_NTFY_TOPIC, PNL_HUB_NTFY_SERVER,
PNL_HUB_CLICK_URL, PNL_HUB_BETADESK_URL, PNL_HUB_BETADESK_PEAK_URL,
PNL_HUB_CORS_ORIGINS (comma-separated).
"""

import os
import json
import asyncio
import secrets
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Dict, Any

import httpx
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

# =============================================================================
# CONFIGURATION & PERSISTENCE
# =============================================================================
CONFIG_PATH = Path(__file__).parent / "config.json"

DEFAULT_CONFIG = {
    "betadesk_url": "http://127.0.0.1:8742",
    "betadesk_peak_url": "http://127.0.0.1:8789",
    "host": "127.0.0.1",
    "port": 8800,
    "market_start": "09:00",
    "market_end": "16:30",
    "poll_interval_open_sec": 15,
    "poll_interval_closed_sec": 60,
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": f"pnl-hub-{secrets.token_hex(6)}",
    "click_url": "",
}


def _load_config() -> dict:
    """Merge config.json over defaults; corrupt/non-dict files fall back to
    defaults with a warning and are left untouched on disk."""
    config = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                config.update(loaded)
            else:
                print(f"WARNING: {CONFIG_PATH} is not a JSON object; using defaults")
        except Exception as exc:
            print(f"WARNING: could not parse {CONFIG_PATH} ({exc}); using defaults")
    else:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    # Environment overrides (ntfy topic / click URL / bind / bot URLs).
    env_map = {
        "PNL_HUB_HOST": "host", "PNL_HUB_BETADESK_URL": "betadesk_url",
        "PNL_HUB_BETADESK_PEAK_URL": "betadesk_peak_url",
        "PNL_HUB_NTFY_TOPIC": "ntfy_topic", "NTFY_TOPIC": "ntfy_topic",
        "PNL_HUB_NTFY_SERVER": "ntfy_server", "PNL_HUB_CLICK_URL": "click_url",
    }
    for env_key, cfg_key in env_map.items():
        if os.environ.get(env_key):
            config[cfg_key] = os.environ[env_key]
    if os.environ.get("PNL_HUB_PORT"):
        config["port"] = int(os.environ["PNL_HUB_PORT"])
    return config


CONFIG = _load_config()

NY_TZ = ZoneInfo("America/New_York")

# NYSE holidays. Extend annually from the official NYSE calendar
# (https://www.nyse.com/markets/hours-calendars); early closes end 13:00 ET.
NYSE_HOLIDAYS = {
    "2026-01-01",  # New Year's Day
    "2026-01-19",  # MLK Day
    "2026-02-16",  # Washington's Birthday
    "2026-04-03",  # Good Friday
    "2026-05-25",  # Memorial Day
    "2026-06-19",  # Juneteenth
    "2026-07-03",  # Independence Day (Observed)
    "2026-09-07",  # Labor Day
    "2026-11-26",  # Thanksgiving Day
    "2026-12-25",  # Christmas Day
    "2027-01-01",  # New Year's Day
    "2027-01-18",  # MLK Day
    "2027-02-15",  # Washington's Birthday
    "2027-03-26",  # Good Friday
    "2027-05-31",  # Memorial Day
    "2027-06-18",  # Juneteenth (observed; Jun 19 is Saturday)
    "2027-07-05",  # Independence Day (observed; Jul 4 is Sunday)
    "2027-09-06",  # Labor Day
    "2027-11-25",  # Thanksgiving Day
    "2027-12-24",  # Christmas Day (observed; Dec 25 is Saturday)
    "2028-01-17",  # MLK Day
    "2028-02-21",  # Washington's Birthday
    "2028-04-14",  # Good Friday
    "2028-05-29",  # Memorial Day
    "2028-06-19",  # Juneteenth
    "2028-07-04",  # Independence Day
    "2028-09-04",  # Labor Day
    "2028-11-23",  # Thanksgiving Day
    "2028-12-25",  # Christmas Day
}
# Early closes (13:00 ET): day after Thanksgiving, Christmas Eve / Jul 3
# when they are trading days. Verify against the NYSE calendar yearly.
NYSE_EARLY_CLOSES = {"2026-11-27", "2026-12-24", "2027-11-26", "2028-11-24"}

# =============================================================================
# DATA AGGREGATOR
# =============================================================================
class BotDataAggregator:
    def __init__(self):
        self.cached_state: Dict[str, Any] = {
            "timestamp": datetime.now(NY_TZ).isoformat(),
            "market_open": False,
            "market_status_text": "Market Closed",
            "total_day_pnl": 0.0,
            "total_realized_pnl": 0.0,
            "total_unrealized_pnl": 0.0,
            "total_positions_count": 0,
            "betadesk": {
                "online": False,
                "realized_pnl": 0.0,
                "unrealized_pnl": 0.0,
                "day_pnl": 0.0,
                "win_rate": 0.0,
                "total_trades": 0,
                "positions_count": 0,
                "positions": []
            },
            "betadesk_peak": {
                "online": False,
                "realized_pnl": 0.0,
                "unrealized_pnl": 0.0,
                "day_pnl": 0.0,
                "win_rate": 0.0,
                "total_trades": 0,
                "positions_count": 0,
                "positions": []
            }
        }
        self.last_notification_text = ""

    def is_market_open(self) -> tuple[bool, str]:
        """Check if US Market is currently within the configured ET window."""
        now = datetime.now(NY_TZ)
        date_str = now.strftime("%Y-%m-%d")
        
        # Check Weekend
        if now.weekday() >= 5:
            return False, "Weekend (Market Closed)"
            
        # Check Holiday
        if date_str in NYSE_HOLIDAYS:
            return False, "NYSE Holiday (Market Closed)"
            
        t_now = now.time()
        start_h, start_m = map(int, CONFIG["market_start"].split(":"))
        end_h, end_m = map(int, CONFIG["market_end"].split(":"))
        
        t_start = dtime(start_h, start_m)
        t_end = dtime(end_h, end_m)
        if date_str in NYSE_EARLY_CLOSES:
            t_end = min(t_end, dtime(13, 0))
        tz = now.tzname() or "ET"

        if t_start <= t_now <= t_end:
            return True, f"Trading Active (9:00 AM - 4:30 PM {tz})"
        elif t_now < t_start:
            return False, f"Pre-Market (Opens {CONFIG['market_start']} {tz})"
        else:
            return False, "After-Hours (Market Closed)"

    async def fetch_bot(self, client: httpx.AsyncClient, base_url: str) -> Dict[str, Any]:
        """Query /metrics and /positions from a bot instance."""
        res = {
            "online": False,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "day_pnl": 0.0,
            "win_rate": 0.0,
            "total_trades": 0,
            "positions_count": 0,
            "positions": []
        }
        # =============================================================================
        # [MODIFIED 2026-10-24]: Support both /api/metrics and /metrics endpoints
        # ORIGINAL INTENT: Queried f"{base_url}/metrics" and f"{base_url}/positions" directly.
        # REASON FOR CHANGE: AlphaDesk FastAPI router uses prefix="/api", so routes are /api/metrics and /api/positions.
        # SAFE ROLLBACK: Revert to previous calls preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # try:
        #     r_metrics = await client.get(f"{base_url}/metrics", timeout=1.0)
        #     if r_metrics.status_code == 200:
        #         m_data = r_metrics.json()
        #         stats = m_data.get("stats", {})
        #         res["online"] = True
        #         res["realized_pnl"] = float(stats.get("day_realized_pnl") or stats.get("realized_pnl") or 0.0)
        #         res["win_rate"] = float(stats.get("win_rate") or 0.0)
        #         res["total_trades"] = int(stats.get("total_trades") or 0)
        # except Exception:
        #     pass
        # 
        # try:
        #     r_pos = await client.get(f"{base_url}/positions", timeout=1.0)
        #     if r_pos.status_code == 200:
        #         pos_list = r_pos.json()
        #         res["positions_count"] = len(pos_list)
        #         unrealized = sum(float(p.get("unrealized_pnl") or 0.0) for p in pos_list)
        #         res["unrealized_pnl"] = round(unrealized, 2)
        #         res["positions"] = pos_list
        # except Exception:
        #     pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        try:
            r_metrics = await client.get(f"{base_url}/api/metrics", timeout=1.0)
            if r_metrics.status_code != 200:
                r_metrics = await client.get(f"{base_url}/metrics", timeout=1.0)
            if r_metrics.status_code == 200:
                m_data = r_metrics.json()
                stats = m_data.get("stats", {})
                res["online"] = True
                # day_realized_pnl is the session figure; realized_pnl may be
                # lifetime. Never present lifetime as day P&L (0.0 day value
                # must not fall through to lifetime either).
                day_realized = stats.get("day_realized_pnl")
                lifetime = stats.get("realized_pnl")
                res["lifetime_realized_pnl"] = float(lifetime) if lifetime is not None else None
                res["realized_pnl_scope"] = "day" if day_realized is not None else "lifetime_unavailable_for_day"
                res["realized_pnl"] = float(day_realized) if day_realized is not None else 0.0
                res["win_rate"] = float(stats.get("win_rate") or 0.0)
                res["total_trades"] = int(stats.get("total_trades") or 0)
        except Exception:
            pass

        try:
            r_pos = await client.get(f"{base_url}/api/positions", timeout=1.0)
            if r_pos.status_code != 200:
                r_pos = await client.get(f"{base_url}/positions", timeout=1.0)
            if r_pos.status_code == 200:
                pos_list = r_pos.json()
                res["positions_count"] = len(pos_list)
                unrealized = sum(float(p.get("unrealized_pnl") or 0.0) for p in pos_list)
                res["unrealized_pnl"] = round(unrealized, 2)
                res["positions"] = pos_list
        except Exception:
            pass
        # =============================================================================

        res["day_pnl"] = round(res["realized_pnl"] + res["unrealized_pnl"], 2)
        return res

    async def update(self):
        """Aggregate data from both bots and push notification if market is open."""
        is_open, status_text = self.is_market_open()
        
        async with httpx.AsyncClient() as client:
            beta_task = self.fetch_bot(client, CONFIG["betadesk_url"])
            peak_task = self.fetch_bot(client, CONFIG["betadesk_peak_url"])
            beta_data, peak_data = await asyncio.gather(beta_task, peak_task)

        total_realized = round(beta_data["realized_pnl"] + peak_data["realized_pnl"], 2)
        total_unrealized = round(beta_data["unrealized_pnl"] + peak_data["unrealized_pnl"], 2)
        total_day_pnl = round(total_realized + total_unrealized, 2)
        total_positions = beta_data["positions_count"] + peak_data["positions_count"]

        now_ny = datetime.now(NY_TZ)
        self.cached_state = {
            "timestamp": now_ny.strftime("%Y-%m-%d %H:%M:%S ") + (now_ny.tzname() or "ET"),
            "market_open": is_open,
            "market_status_text": status_text,
            "total_day_pnl": total_day_pnl,
            "total_realized_pnl": total_realized,
            "total_unrealized_pnl": total_unrealized,
            "total_positions_count": total_positions,
            "betadesk": beta_data,
            "betadesk_peak": peak_data
        }

        # Handle Notification Tile
        if is_open:
            await self.push_live_tile()
        else:
            # If market closed just now, send final dismissal
            if self.last_notification_text != "DISMISSED":
                await self.dismiss_notification()

    async def push_live_tile(self):
        """Push an updated live card to Ntfy (replaces in-place without buzzing)."""
        tot = self.cached_state["total_day_pnl"]
        sign = "+" if tot >= 0 else ""
        icon = "chart_with_upwards_trend,moneybag" if tot >= 0 else "chart_with_downwards_trend,chart"
        
        b = self.cached_state["betadesk"]
        p = self.cached_state["betadesk_peak"]
        
        b_pnl = f"+${b['day_pnl']:.2f}" if b['day_pnl'] >= 0 else f"-${abs(b['day_pnl']):.2f}"
        p_pnl = f"+${p['day_pnl']:.2f}" if p['day_pnl'] >= 0 else f"-${abs(p['day_pnl']):.2f}"
        
        title = f"P&L: {sign}${tot:.2f} | Open: {self.cached_state['total_positions_count']}"
        body = (
            f"🤖 Beta: {b_pnl} ({b['positions_count']} pos)\n"
            f"⚡ Peak: {p_pnl} ({p['positions_count']} pos)\n"
            f"Unrealized: ${self.cached_state['total_unrealized_pnl']:+.2f} • Updated {datetime.now(NY_TZ).strftime('%I:%M:%S %p')}"
        )

        headers = {
            "Title": title,
            "Priority": "low",          # Silent update, never annoys with sound
            "Tags": icon,
            "X-Click": CONFIG.get("click_url") or f"http://127.0.0.1:{CONFIG['port']}",
            "X-Clear": "pnl-live-tile"  # Ensures only 1 live card exists on lock screen
        }

        try:
            url = f"{CONFIG['ntfy_server']}/{CONFIG['ntfy_topic']}"
            async with httpx.AsyncClient() as client:
                await client.post(url, data=body.encode("utf-8"), headers=headers, timeout=2.0)
            self.last_notification_text = title
        except Exception:
            pass

    async def dismiss_notification(self):
        """Dismiss lockscreen tile outside market hours so phone stays clean."""
        headers = {
            "Title": "Market Closed • P&L Live Hub",
            "Priority": "min",
            "X-Clear": "pnl-live-tile"
        }
        body = f"Session closed. Live tile will resume next trading day at {CONFIG['market_start']} ET."
        try:
            url = f"{CONFIG['ntfy_server']}/{CONFIG['ntfy_topic']}"
            async with httpx.AsyncClient() as client:
                await client.post(url, data=body.encode("utf-8"), headers=headers, timeout=2.0)
            self.last_notification_text = "DISMISSED"
        except Exception:
            pass


aggregator = BotDataAggregator()

# =============================================================================
# FASTAPI APPLICATION & DASHBOARD
# =============================================================================
@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(background_scheduler())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="AlphaDesk Mobile P&L Hub", lifespan=lifespan)
_cors = [o.strip() for o in os.environ.get(
    "PNL_HUB_CORS_ORIGINS",
    "http://127.0.0.1:8800,http://localhost:8800,http://127.0.0.1:8742,http://localhost:8742",
).split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_cors, allow_methods=["GET"], allow_headers=["*"])


def _require_token(request: Request) -> None:
    """Force-update/test-tile auth: PNL_HUB_TOKEN header/query when set;
    mandatory (fail closed) when bound beyond loopback without a token."""
    token = os.environ.get("PNL_HUB_TOKEN", "")
    host = str(CONFIG.get("host", "127.0.0.1"))
    if not token:
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise HTTPException(403, "PNL_HUB_TOKEN must be set when PNL hub is bound beyond loopback")
        return
    supplied = request.headers.get("x-pnl-hub-token") or request.query_params.get("token", "")
    if not secrets.compare_digest(supplied, token):
        raise HTTPException(401, "invalid or missing PNL hub token")

@app.get("/api/pnl")
async def get_pnl():
    """Single aggregated JSON endpoint for Home Screen Widget & External Polling."""
    return aggregator.cached_state

@app.get("/api/force-update")
async def force_update(request: Request):
    """Trigger an immediate update & push notification."""
    _require_token(request)
    await aggregator.update()
    return {"status": "ok", "state": aggregator.cached_state}


@app.get("/api/test-tile")
async def test_tile(request: Request):
    """Send a test live-tile notification (dashboard Test Lock Screen button)."""
    _require_token(request)
    await aggregator.update()
    await aggregator.push_live_tile()
    return {"status": "ok", "state": aggregator.cached_state}

# =============================================================================
# [ADDED 2026-10-24]: Dedicated Desktop Home Screen Widget endpoint
# REASON: Formats live P&L data cleanly for Android native AppWidgets (Simple JSON Widget / KWGT).
# -----------------------------------------------------------------------------
# =============================================================================
# [MODIFIED 2026-10-24]: Add optional ?sample=true parameter to /api/widget
# ORIGINAL INTENT: Returned only live bot state which shows $0.00 when bots are offline outside market hours.
# REASON FOR CHANGE: User directive ("show me sample") - enables testing and previewing realistic live trading numbers directly on home screen widget.
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# @app.get("/api/widget")
# async def widget_summary():
#     """Clean formatted endpoint designed specifically for Android Desktop AppWidgets."""
#     s = aggregator.cached_state
#     tot = s["total_day_pnl"]
#     tot_sign = "+" if tot >= 0 else ""
#     icon = "🟢" if tot >= 0 else "🔴"
#     b = s["betadesk"]
#     p = s["betadesk_peak"]
#     b_sign = "+" if b["day_pnl"] >= 0 else ""
#     p_sign = "+" if p["day_pnl"] >= 0 else ""
# 
#     return {
#         "title": f"{icon} TOTAL P&L: {tot_sign}${tot:.2f}",
#         "session": "● NYSE ACTIVE" if s["market_open"] else f"🌙 {s['market_status_text']}",
#         "betadesk": f"🤖 Beta: {b_sign}${b['day_pnl']:.2f} ({b['positions_count']} pos | {b['win_rate']}%)",
#         "peak": f"⚡ Peak: {p_sign}${p['day_pnl']:.2f} ({p['positions_count']} pos | {p['win_rate']}%)",
#         "unrealized": f"Unrealized: ${s['total_unrealized_pnl']:+.2f}",
#         "open_positions_count": s["total_positions_count"],
#         "last_sync": s["timestamp"]
#     }
# -----------------------------------------------------------------------------
# [NEW CODE]:
@app.get("/api/widget")
async def widget_summary(sample: bool = False):
    """Clean formatted endpoint designed specifically for Android Desktop AppWidgets."""
    if sample:
        return {
            "title": "🟢 TOTAL P&L: +$1,248.50 (+2.4%)",
            "session": "● NYSE ACTIVE (09:00 - 16:30 ET)",
            "betadesk": "🤖 Beta: +$820.00 (3 pos | 68% win)",
            "peak": "⚡ Peak: +$428.50 (2 pos | 75% win)",
            "unrealized": "Unrealized: +$398.50",
            "open_positions_count": 5,
            "last_sync": "14:25:10 ET"
        }

    s = aggregator.cached_state
    tot = s["total_day_pnl"]
    tot_sign = "+" if tot >= 0 else ""
    icon = "🟢" if tot >= 0 else "🔴"
    b = s["betadesk"]
    p = s["betadesk_peak"]
    b_sign = "+" if b["day_pnl"] >= 0 else ""
    p_sign = "+" if p["day_pnl"] >= 0 else ""

    return {
        "title": f"{icon} TOTAL P&L: {tot_sign}${tot:.2f}",
        "session": "● NYSE ACTIVE" if s["market_open"] else f"🌙 {s['market_status_text']}",
        "betadesk": f"🤖 Beta: {b_sign}${b['day_pnl']:.2f} ({b['positions_count']} pos | {b['win_rate']}%)",
        "peak": f"⚡ Peak: {p_sign}${p['day_pnl']:.2f} ({p['positions_count']} pos | {p['win_rate']}%)",
        "unrealized": f"Unrealized: ${s['total_unrealized_pnl']:+.2f}",
        "open_positions_count": s["total_positions_count"],
        "last_sync": s["timestamp"]
    }

# =============================================================================
# [ADDED 2026-10-24]: Dedicated Live Pixel-Perfect Widget Card UI for Android Homescreens
# =============================================================================
@app.get("/widget", response_class=HTMLResponse)
async def widget_card_view(sample: bool = False):
    """Pixel-perfect standalone Widget Card designed specifically for Android Homescreen Web Widgets."""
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
        /* =============================================================================
        [MODIFIED 2026-10-24]: Dock widget card directly to top of mobile page
        ORIGINAL INTENT: Centered vertically in middle of viewport via align-items: center.
        REASON FOR CHANGE: User directive ("just move the widget to top of page") to eliminate empty space above widget.
        SAFE ROLLBACK: Revert html, body to align-items: center; justify-content: center.
        -----------------------------------------------------------------------------
        [PREVIOUS CODE - PRESERVED]:
        html, body {{ background: transparent; width: 100%; height: 100%; overflow: hidden; display: flex; align-items: center; justify-content: center; }}
        -----------------------------------------------------------------------------
        [NEW CODE]: */
        /* =============================================================================
        [MODIFIED 2026-10-24]: Ultra-compact widget dimensions tailored to Samsung One UI 5x2 frame
        ORIGINAL INTENT: Previous dimensions were ~330px high which caused bottom rows to clip on phone homescreen.
        REASON FOR CHANGE: User directive ("just decrese the size to fit the frame, see my homescreen you will get to know") - scaled down typography (P&L 24px, bot P&L 15px) and paddings so all metrics, win rates, and borders fit completely inside the homescreen frame. Added 24px right padding to avoid colliding with the widget app's manual refresh button.
        SAFE ROLLBACK: The original code is preserved below as comments.
        -----------------------------------------------------------------------------
        [PREVIOUS CODE - PRESERVED]:
        html, body {{
            background: #090d16;
            width: 100%;
            min-height: 100vh;
            margin: 0;
            padding: 10px 8px 24px 8px;
            box-sizing: border-box;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: flex-start;
        }}
        .widget-card {{
            width: 100%;
            max-width: 420px;
            background: #11161d;
            border: 1px solid var(--card-border);
            border-radius: 20px;
            padding: 14px;
            box-shadow: 0 12px 36px rgba(0,0,0,0.6);
            backdrop-filter: blur(16px);
        }}
        .header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; padding-bottom: 8px; border-bottom: 1px solid rgba(255,255,255,0.06); }}
        .header-title {{ display: flex; align-items: center; gap: 8px; font-size: 11px; font-weight: 800; letter-spacing: 0.8px; text-transform: uppercase; color: var(--text-main); }}
        .icon-box {{ width: 22px; height: 22px; border-radius: 6px; background: var(--emerald-bg); border: 1px solid var(--emerald-border); display: flex; align-items: center; justify-content: center; font-size: 11px; }}
        .badge {{ display: flex; align-items: center; gap: 5px; font-size: 10px; font-weight: 700; padding: 3px 8px; border-radius: 20px; text-transform: uppercase; letter-spacing: 0.5px; }}
        .badge-live {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); color: var(--emerald); }}
        .dot {{ width: 6px; height: 6px; border-radius: 50%; background: var(--emerald); box-shadow: 0 0 8px var(--emerald); animation: pulse 2s infinite; }}
        @keyframes pulse {{ 0%, 100% {{ opacity: 1; transform: scale(1); }} 50% {{ opacity: 0.4; transform: scale(0.85); }} }}
        
        .hero {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); border-radius: 14px; padding: 12px 10px; text-align: center; margin-bottom: 10px; }}
        .hero-title {{ font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.8px; color: var(--text-dim); margin-bottom: 2px; }}
        .hero-pnl {{ font-size: 32px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--emerald); letter-spacing: -0.5px; line-height: 1.1; margin-bottom: 8px; text-shadow: 0 0 20px rgba(63, 185, 80, 0.3); }}
        
        .sub-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; padding-top: 8px; border-top: 1px solid rgba(255,255,255,0.06); }}
        .sub-box {{ background: rgba(0, 0, 0, 0.45); border-radius: 8px; padding: 6px 4px; text-align: center; }}
        .sub-label {{ font-size: 9px; color: var(--text-dim); margin-bottom: 2px; text-transform: uppercase; font-weight: 600; }}
        .sub-val {{ font-size: 11px; font-weight: 800; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text-main); }}
        
        .bots-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
        .bot-card {{ border-radius: 12px; padding: 10px 10px; }}
        .bot-beta {{ background: var(--cyan-bg); border: 1px solid var(--cyan-border); }}
        .bot-peak {{ background: var(--purple-bg); border: 1px solid var(--purple-border); }}
        .bot-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }}
        .bot-name {{ font-size: 11px; font-weight: 800; }}
        .bot-name-beta {{ color: var(--cyan); }}
        .bot-name-peak {{ color: var(--purple); }}
        .bot-tag {{ font-size: 8px; font-weight: 800; padding: 2px 5px; border-radius: 4px; text-transform: uppercase; }}
        .bot-tag-beta {{ background: rgba(56, 189, 248, 0.2); color: #bae6fd; }}
        .bot-tag-peak {{ background: rgba(192, 132, 252, 0.2); color: #f3e8ff; }}
        .bot-pnl {{ font-size: 18px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-bottom: 4px; }}
        .bot-pnl-beta {{ color: var(--cyan); }}
        .bot-pnl-peak {{ color: var(--purple); }}
        .bot-meta {{ display: flex; justify-content: space-between; font-size: 9px; color: var(--text-dim); font-weight: 600; }}
        -----------------------------------------------------------------------------
        [NEW CODE]: */
        /* =============================================================================
        [MODIFIED 2026-10-24]: Constrain widget width to 320px and center horizontally for Samsung One UI
        ORIGINAL INTENT: Used width: 100%, max-width: 400px which caused horizontal overflow and left-edge clipping on Samsung S22 Ultra 5x2 frame.
        REASON FOR CHANGE: User directive ("reduce the width and center it, check my screen") - ensures full visibility of "ALPHADESK", badges, bot cards, and refresh icon.
        SAFE ROLLBACK: Revert to previous CSS preserved below.
        -----------------------------------------------------------------------------
        [PREVIOUS CODE - PRESERVED]:
        html, body {{
            background: transparent;
            width: 100%;
            height: 100%;
            margin: 0;
            padding: 2px 4px;
            box-sizing: border-box;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: flex-start;
            overflow: hidden;
        }}
        .widget-card {{
            width: 100%;
            max-width: 400px;
            background: #11161d;
            border: 1px solid var(--card-border);
            border-radius: 14px;
            padding: 8px 10px;
            box-shadow: 0 4px 16px rgba(0,0,0,0.4);
            backdrop-filter: blur(12px);
        }}
        .header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 5px; padding-bottom: 4px; padding-right: 24px; border-bottom: 1px solid rgba(255,255,255,0.06); }}
        .header-title {{ display: flex; align-items: center; gap: 6px; font-size: 10px; font-weight: 800; letter-spacing: 0.6px; text-transform: uppercase; color: var(--text-main); }}
        .icon-box {{ width: 18px; height: 18px; border-radius: 5px; background: var(--emerald-bg); border: 1px solid var(--emerald-border); display: flex; align-items: center; justify-content: center; font-size: 10px; }}
        .badge {{ display: flex; align-items: center; gap: 4px; font-size: 8.5px; font-weight: 700; padding: 2px 6px; border-radius: 12px; text-transform: uppercase; letter-spacing: 0.4px; }}
        .badge-live {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); color: var(--emerald); }}
        .dot {{ width: 5px; height: 5px; border-radius: 50%; background: var(--emerald); box-shadow: 0 0 6px var(--emerald); animation: pulse 2s infinite; }}
        @keyframes pulse {{ 0%, 100% {{ opacity: 1; transform: scale(1); }} 50% {{ opacity: 0.4; transform: scale(0.85); }} }}
        
        .hero {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); border-radius: 10px; padding: 6px 8px; text-align: center; margin-bottom: 6px; }}
        .hero-title {{ font-size: 8.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.6px; color: var(--text-dim); margin-bottom: 1px; }}
        .hero-pnl {{ font-size: 24px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--emerald); letter-spacing: -0.5px; line-height: 1.05; margin-bottom: 5px; text-shadow: 0 0 16px rgba(63, 185, 80, 0.25); }}
        
        .sub-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px; padding-top: 5px; border-top: 1px solid rgba(255,255,255,0.06); }}
        .sub-box {{ background: rgba(0, 0, 0, 0.45); border-radius: 6px; padding: 3px 2px; text-align: center; }}
        .sub-label {{ font-size: 7.5px; color: var(--text-dim); margin-bottom: 1px; text-transform: uppercase; font-weight: 600; }}
        .sub-val {{ font-size: 9.5px; font-weight: 800; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--text-main); }}
        
        .bots-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }}
        .bot-card {{ border-radius: 10px; padding: 6px 8px; }}
        .bot-beta {{ background: var(--cyan-bg); border: 1px solid var(--cyan-border); }}
        .bot-peak {{ background: var(--purple-bg); border: 1px solid var(--purple-border); }}
        .bot-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 2px; }}
        .bot-name {{ font-size: 9.5px; font-weight: 800; }}
        .bot-name-beta {{ color: var(--cyan); }}
        .bot-name-peak {{ color: var(--purple); }}
        .bot-tag {{ font-size: 7px; font-weight: 800; padding: 1px 4px; border-radius: 3px; text-transform: uppercase; }}
        .bot-tag-beta {{ background: rgba(56, 189, 248, 0.2); color: #bae6fd; }}
        .bot-tag-peak {{ background: rgba(192, 132, 252, 0.2); color: #f3e8ff; }}
        .bot-pnl {{ font-size: 15px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; margin-bottom: 2px; line-height: 1.1; }}
        .bot-pnl-beta {{ color: var(--cyan); }}
        .bot-pnl-peak {{ color: var(--purple); }}
        .bot-meta {{ display: flex; justify-content: space-between; font-size: 8px; color: var(--text-dim); font-weight: 600; line-height: 1.1; }}
        .bot-meta b {{ color: var(--text-main); }}
        -----------------------------------------------------------------------------
        [NEW CODE]: */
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
        .dot {{ width: 5px; height: 5px; border-radius: 50%; background: var(--emerald); box-shadow: 0 0 6px var(--emerald); animation: pulse 2s infinite; }}
        @keyframes pulse {{ 0%, 100% {{ opacity: 1; transform: scale(1); }} 50% {{ opacity: 0.4; transform: scale(0.85); }} }}
        
        .hero {{ background: var(--emerald-bg); border: 1px solid var(--emerald-border); border-radius: 8px; padding: 5px 6px; text-align: center; margin-bottom: 4px; }}
        .hero-title {{ font-size: 8px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-dim); margin-bottom: 1px; }}
        .hero-pnl {{ font-size: 20px; font-weight: 900; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--emerald); letter-spacing: -0.5px; line-height: 1.05; margin-bottom: 3px; text-shadow: 0 0 14px rgba(63, 185, 80, 0.25); }}
        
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
        .bot-pnl-beta {{ color: var(--cyan); }}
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
            <div id="sessionBadge" class="badge badge-live">
                <span id="sessionDot" class="dot"></span>
                <span id="sessionText">NYSE ACTIVE</span>
            </div>
        </div>

        <div id="heroCard" class="hero">
            <div class="hero-title">Total Day P&L (Aggregated)</div>
            <div id="totalPnl" class="hero-pnl">+$1,248.50</div>
            <div class="sub-grid">
                <div class="sub-box">
                    <div class="sub-label">Realized</div>
                    <div id="realizedVal" class="sub-val" style="color: var(--emerald);">+$850.00</div>
                </div>
                <div class="sub-box">
                    <div class="sub-label">Unrealized</div>
                    <div id="unrealizedVal" class="sub-val" style="color: var(--emerald);">+$398.50</div>
                </div>
                <div class="sub-box">
                    <div class="sub-label">Open Pos</div>
                    <div id="posVal" class="sub-val">5 Trades</div>
                </div>
            </div>
        </div>

        <div class="bots-grid">
            <div class="bot-card bot-beta">
                <div class="bot-head">
                    <span class="bot-name bot-name-beta">🤖 Betadesk</span>
                    <span id="betaBadge" class="bot-tag bot-tag-beta">OFFLINE</span>
                </div>
                <div id="betaPnl" class="bot-pnl bot-pnl-beta">+$820.00</div>
                <div class="bot-meta">
                    <span>Pos: <b id="betaPos">3</b></span>
                    <span>Win: <b id="betaWin">68%</b></span>
                </div>
            </div>

            <div class="bot-card bot-peak">
                <div class="bot-head">
                    <span class="bot-name bot-name-peak">⚡ Peak</span>
                    <span id="peakBadge" class="bot-tag bot-tag-peak">OFFLINE</span>
                </div>
                <div id="peakPnl" class="bot-pnl bot-pnl-peak">+$428.50</div>
                <div class="bot-meta">
                    <span>Pos: <b id="peakPos">2</b></span>
                    <span>Win: <b id="peakWin">75%</b></span>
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
                const res = await fetch('/api/pnl');
                const d = await res.json();
                
                const tot = d.total_day_pnl;
                const elTot = document.getElementById('totalPnl');
                elTot.innerText = fmt(tot);
                elTot.style.color = tot >= 0 ? 'var(--emerald)' : 'var(--rose)';
                
                document.getElementById('realizedVal').innerText = fmt(d.total_realized_pnl);
                document.getElementById('realizedVal').style.color = d.total_realized_pnl >= 0 ? 'var(--emerald)' : 'var(--rose)';
                
                document.getElementById('unrealizedVal').innerText = fmt(d.total_unrealized_pnl);
                document.getElementById('unrealizedVal').style.color = d.total_unrealized_pnl >= 0 ? 'var(--emerald)' : 'var(--rose)';
                
                document.getElementById('posVal').innerText = d.total_positions_count + ' Trades';
                
                const sText = document.getElementById('sessionText');
                sText.innerText = d.market_open ? 'NYSE ACTIVE' : 'MARKET CLOSED';
                
                const b = d.betadesk;
                document.getElementById('betaBadge').innerText = b.online ? 'LIVE' : 'OFFLINE';
                document.getElementById('betaPnl').innerText = fmt(b.day_pnl);
                document.getElementById('betaPos').innerText = b.positions_count;
                document.getElementById('betaWin').innerText = b.win_rate + '%';
                
                const p = d.betadesk_peak;
                document.getElementById('peakBadge').innerText = p.online ? 'LIVE' : 'OFFLINE';
                document.getElementById('peakPnl').innerText = fmt(p.day_pnl);
                document.getElementById('peakPos').innerText = p.positions_count;
                document.getElementById('peakWin').innerText = p.win_rate + '%';
            }} catch(e) {{}}
        }}

        if (!isSample) {{
            setInterval(syncWidget, 4000);
            syncWidget();
        }}
    </script>
</body>
</html>
"""

# =============================================================================
# =============================================================================

# =============================================================================
# [MODIFIED 2026-10-24]: Ultra-Trendy Glassmorphism OLED Homescreen Live Widget & PWA Manifest
# ORIGINAL INTENT: Basic mobile dashboard showing bot status cards and open positions.
# REASON FOR CHANGE: User directive ("u design a trendy widget for homescreen") to deliver a luxury, cyberpunk/Bloomberg-style live widget with OLED power efficiency, glowing P&L metrics, tabular typography, and 1-tap Home Screen installation.
# SAFE ROLLBACK: The original code is preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# @app.get("/", response_class=HTMLResponse)
# async def dashboard_view():
#     """Mobile-first PWA live tile interface."""
#     topic = CONFIG['ntfy_topic']
#     return f"""<!DOCTYPE html>
# <html lang="en">
# <head>
#     <meta charset="UTF-8">
#     <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
#     <meta name="apple-mobile-web-app-capable" content="yes">
#     <meta name="mobile-web-app-capable" content="yes">
#     <meta name="theme-color" content="#0a0e14">
#     <title>P&L Live Hub</title>
#     <style>
#         :root {{
#             --bg: #090c10;
#             --card-bg: #161b22;
#             --card-border: #30363d;
#             --text-main: #f0f6fc;
#             --text-dim: #8b949e;
#             --green: #2ea043;
#             --green-glow: rgba(46, 160, 67, 0.25);
#             --red: #f85149;
#             --red-glow: rgba(248, 81, 73, 0.25);
#             --blue: #58a6ff;
#         }}
#         * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
#         body {{ background: var(--bg); color: var(--text-main); padding: 16px; min-height: 100vh; }}
#         .header {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--card-border); }}
#         .title {{ font-size: 16px; font-weight: 700; letter-spacing: 0.5px; text-transform: uppercase; color: var(--text-dim); display: flex; align-items: center; gap: 8px; }}
#         .pulse {{ width: 10px; height: 10px; border-radius: 50%; background: var(--green); box-shadow: 0 0 10px var(--green); }}
#         .status-badge {{ font-size: 11px; padding: 4px 10px; border-radius: 20px; font-weight: 600; text-transform: uppercase; background: #21262d; color: var(--text-dim); }}
#         .status-open {{ background: rgba(46, 160, 67, 0.2); color: #3fb950; border: 1px solid rgba(46, 160, 67, 0.4); }}
#         
#         .hero-card {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 16px; padding: 24px 20px; margin-bottom: 16px; text-align: center; position: relative; overflow: hidden; }}
#         .hero-label {{ font-size: 13px; font-weight: 600; color: var(--text-dim); text-transform: uppercase; letter-spacing: 1px; margin-bottom: 6px; }}
#         .hero-value {{ font-size: 42px; font-weight: 800; letter-spacing: -1px; margin-bottom: 12px; transition: color 0.3s; }}
#         .hero-sub {{ display: flex; justify-content: center; gap: 20px; font-size: 13px; color: var(--text-dim); }}
#         .hero-sub span b {{ color: var(--text-main); }}
# 
#         .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 16px; }}
#         .bot-card {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 14px; padding: 16px; }}
#         .bot-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }}
#         .bot-name {{ font-size: 14px; font-weight: 700; color: var(--text-main); }}
#         .bot-status {{ font-size: 10px; font-weight: 700; padding: 2px 6px; border-radius: 6px; background: #30363d; color: var(--text-dim); }}
#         .bot-online {{ background: rgba(56, 139, 253, 0.2); color: var(--blue); }}
#         .bot-val {{ font-size: 24px; font-weight: 800; margin-bottom: 8px; }}
#         .bot-meta {{ font-size: 12px; color: var(--text-dim); line-height: 1.6; }}
#         .bot-meta span {{ color: var(--text-main); font-weight: 600; }}
# 
#         .pos-section {{ background: var(--card-bg); border: 1px solid var(--card-border); border-radius: 14px; padding: 16px; margin-bottom: 16px; }}
#         .pos-title {{ font-size: 13px; font-weight: 700; text-transform: uppercase; color: var(--text-dim); margin-bottom: 12px; }}
#         .pos-item {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid rgba(255,255,255,0.05); font-size: 13px; }}
#         .pos-item:last-child {{ border-bottom: none; }}
#         .pos-sym {{ font-weight: 700; color: var(--text-main); }}
#         .pos-sub {{ font-size: 11px; color: var(--text-dim); }}
# 
#         .pos {{ color: #3fb950; }}
#         .neg {{ color: #f85149; }}
#         .footer {{ text-align: center; font-size: 11px; color: var(--text-dim); margin-top: 20px; }}
#         .ntfy-link {{ display: inline-block; margin-top: 8px; font-size: 12px; color: var(--blue); text-decoration: none; font-weight: 600; }}
#     </style>
# </head>
# <body>
#     <div class="header">
#         <div class="title">
#             <div class="pulse" id="pulseDot"></div>
#             <span>BOTS LIVE HUB</span>
#         </div>
#         <div class="status-badge" id="mktBadge">Connecting...</div>
#     </div>
# 
#     <div class="hero-card" id="heroCard">
#         <div class="hero-label">Total Day P&L</div>
#         <div class="hero-value" id="totalPnl">$0.00</div>
#         <div class="hero-sub">
#             <span>Realized: <b id="totalRealized">$0.00</b></span>
#             <span>Unrealized: <b id="totalUnrealized">$0.00</b></span>
#         </div>
#     </div>
# 
#     <div class="grid">
#         <div class="bot-card">
#             <div class="bot-head">
#                 <span class="bot-name">🤖 Betadesk</span>
#                 <span class="bot-status" id="betaStatus">OFFLINE</span>
#             </div>
#             <div class="bot-val" id="betaPnl">$0.00</div>
#             <div class="bot-meta">
#                 <div>Positions: <span id="betaPos">0</span></div>
#                 <div>Win Rate: <span id="betaWin">0%</span></div>
#             </div>
#         </div>
# 
#         <div class="bot-card">
#             <div class="bot-head">
#                 <span class="bot-name">⚡ Peak</span>
#                 <span class="bot-status" id="peakStatus">OFFLINE</span>
#             </div>
#             <div class="bot-val" id="peakPnl">$0.00</div>
#             <div class="bot-meta">
#                 <div>Positions: <span id="peakPos">0</span></div>
#                 <div>Win Rate: <span id="peakWin">0%</span></div>
#             </div>
#         </div>
#     </div>
# 
#     <div class="pos-section">
#         <div class="pos-title">Open Positions (<span id="totalPosCount">0</span>)</div>
#         <div id="positionsContainer">
#             <div style="color: var(--text-dim); font-size: 12px; text-align: center; padding: 10px;">No open positions</div>
#         </div>
#     </div>
# 
#     <div class="footer">
#         <div id="syncTime">Last sync: Just now</div>
#         <div>Active: 9:00 AM – 4:30 PM EST</div>
#         <a class="ntfy-link" href="https://ntfy.sh/{topic}" target="_blank">🔔 Ntfy Topic: {topic}</a>
#     </div>
# 
#     <script>
#         function fmt(n) {{
#             const s = n >= 0 ? "+$" : "-$";
#             return s + Math.abs(n).toFixed(2);
#         }}
#         function cls(n) {{ return n >= 0 ? "pos" : "neg"; }}
# 
#         async function refresh() {{
#             try {{
#                 const res = await fetch('/api/pnl');
#                 const d = await res.json();
#                 
#                 // Hero
#                 const elTot = document.getElementById('totalPnl');
#                 elTot.innerText = fmt(d.total_day_pnl);
#                 elTot.className = 'hero-value ' + cls(d.total_day_pnl);
#                 
#                 document.getElementById('totalRealized').innerText = fmt(d.total_realized_pnl);
#                 document.getElementById('totalUnrealized').innerText = fmt(d.total_unrealized_pnl);
#                 document.getElementById('totalRealized').className = cls(d.total_realized_pnl);
#                 document.getElementById('totalUnrealized').className = cls(d.total_unrealized_pnl);
# 
#                 // Market
#                 const badge = document.getElementById('mktBadge');
#                 badge.innerText = d.market_open ? "LIVE • " + d.market_status_text : d.market_status_text;
#                 badge.className = d.market_open ? "status-badge status-open" : "status-badge";
# 
#                 // Betadesk
#                 const b = d.betadesk;
#                 const elBetaPnl = document.getElementById('betaPnl');
#                 elBetaPnl.innerText = fmt(b.day_pnl);
#                 elBetaPnl.className = 'bot-val ' + cls(b.day_pnl);
#                 document.getElementById('betaPos').innerText = b.positions_count;
#                 document.getElementById('betaWin').innerText = b.win_rate + '% (' + b.total_trades + ')';
#                 const elBetaStat = document.getElementById('betaStatus');
#                 elBetaStat.innerText = b.online ? "LIVE" : "OFFLINE";
#                 elBetaStat.className = b.online ? "bot-status bot-online" : "bot-status";
# 
#                 // Peak
#                 const p = d.betadesk_peak;
#                 const elPeakPnl = document.getElementById('peakPnl');
#                 elPeakPnl.innerText = fmt(p.day_pnl);
#                 elPeakPnl.className = 'bot-val ' + cls(p.day_pnl);
#                 document.getElementById('peakPos').innerText = p.positions_count;
#                 document.getElementById('peakWin').innerText = p.win_rate + '% (' + p.total_trades + ')';
#                 const elPeakStat = document.getElementById('peakStatus');
#                 elPeakStat.innerText = p.online ? "LIVE" : "OFFLINE";
#                 elPeakStat.className = p.online ? "bot-status bot-online" : "bot-status";
# 
#                 // Positions
#                 const allPos = [...(b.positions || []).map(x => ({{...x, bot: 'Beta'}})), ...(p.positions || []).map(x => ({{...x, bot: 'Peak'}}))];
#                 document.getElementById('totalPosCount').innerText = allPos.length;
#                 const cont = document.getElementById('positionsContainer');
#                 if (allPos.length === 0) {{
#                     cont.innerHTML = '<div style="color: var(--text-dim); font-size: 12px; text-align: center; padding: 10px;">No open positions</div>';
#                 }} else {{
#                     cont.innerHTML = allPos.map(x => `
#                         <div class="pos-item">
#                             <div>
#                                 <span class="pos-sym">${{x.symbol}}</span>
#                                 <span class="pos-sub">(${{x.bot}}) ${{x.side}} ${{x.qty}} @ ${{x.entry_price || x.cost_basis}}</span>
#                             </div>
#                             <div style="text-align: right;">
#                                 <div class="${{cls(x.unrealized_pnl)}}" style="font-weight: 700;">${{fmt(x.unrealized_pnl || 0)}}</div>
#                                 <div class="pos-sub">${{x.unrealized_pnl_pct ? (x.unrealized_pnl_pct * 100).toFixed(2) + '%' : ''}}</div>
#                             </div>
#                         </div>
#                     `).join('');
#                 }}
# 
#                 document.getElementById('syncTime').innerText = "Last sync: " + (d.timestamp.split(' ')[1] || d.timestamp);
#             }} catch (e) {{
#                 document.getElementById('mktBadge').innerText = "RECONNECTING";
#             }}
#         }}
# 
#         setInterval(refresh, 4000);
#         refresh();
#     </script>
# </body>
# </html>
# """
# -----------------------------------------------------------------------------
# [NEW CODE]:
@app.get("/manifest.json")
async def get_manifest():
    """PWA Web App Manifest for native homescreen installation."""
    return {
        "name": "AlphaDesk P&L Live Tile",
        "short_name": "AlphaLive",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#030712",
        "theme_color": "#030712",
        "orientation": "portrait",
        "icons": [
            {
                "src": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0%25' y1='0%25' x2='100%25' y2='100%25'%3E%3Cstop offset='0%25' stop-color='%2310b981'/%3E%3Cstop offset='100%25' stop-color='%2306b6d4'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='512' height='512' rx='128' fill='%23030712'/%3E%3Cpath d='M96 352l96-128 96 64 128-160' stroke='url(%23g)' stroke-width='42' stroke-linecap='round' stroke-linejoin='round' fill='none'/%3E%3Ccircle cx='416' cy='128' r='28' fill='%2310b981'/%3E%3C/svg%3E",
                "sizes": "512x512",
                "type": "image/svg+xml",
                "purpose": "any maskable"
            }
        ]
    }

@app.get("/", response_class=HTMLResponse)
async def dashboard_view():
    """Trendy Glassmorphic OLED Homescreen Widget & Live Tile."""
    topic = CONFIG['ntfy_topic']
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="theme-color" content="#030712">
    <link rel="manifest" href="/manifest.json">
    <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ccircle cx='50' cy='50' r='46' fill='%23030712' stroke='%2310b981' stroke-width='6'/%3E%3Cpath d='M25 65 L45 40 L60 52 L78 28' stroke='%2310b981' stroke-width='8' stroke-linecap='round' stroke-linejoin='round' fill='none'/%3E%3C/svg%3E">
    <title>AlphaLive • P&L Live Tile</title>
    <style>
        :root {{
            --bg: #030712;
            --surface: rgba(15, 23, 42, 0.72);
            --surface-hover: rgba(30, 41, 59, 0.85);
            --border: rgba(255, 255, 255, 0.08);
            --border-glow: rgba(16, 185, 129, 0.35);
            --emerald: #10b981;
            --emerald-glow: rgba(16, 185, 129, 0.25);
            --rose: #f43f5e;
            --rose-glow: rgba(244, 63, 94, 0.25);
            --cyan: #06b6d4;
            --purple: #a855f7;
            --amber: #f59e0b;
            --text-main: #f8fafc;
            --text-dim: #94a3b8;
            --text-muted: #64748b;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif; -webkit-tap-highlight-color: transparent; }}
        body {{
            background: var(--bg);
            color: var(--text-main);
            padding: calc(env(safe-area-inset-top, 14px) + 12px) 16px calc(env(safe-area-inset-bottom, 14px) + 16px);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            overflow-x: hidden;
        }}

        /* Atmospheric Ambient Radial Glow */
        .ambient-glow {{
            position: fixed;
            top: -100px;
            left: 50%;
            transform: translateX(-50%);
            width: 380px;
            height: 380px;
            background: radial-gradient(circle, rgba(16, 185, 129, 0.12) 0%, rgba(6, 182, 212, 0.05) 50%, transparent 70%);
            pointer-events: none;
            z-index: 0;
            transition: background 0.6s ease;
        }}
        .ambient-glow.down {{
            background: radial-gradient(circle, rgba(244, 63, 94, 0.12) 0%, rgba(245, 158, 11, 0.05) 50%, transparent 70%);
        }}

        .container {{ position: relative; z-index: 1; max-width: 500px; margin: 0 auto; width: 100%; }}

        /* Top Header */
        .nav-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 14px;
        }}
        .brand {{
            display: flex;
            align-items: center;
            gap: 10px;
        }}
        .brand-icon {{
            width: 32px;
            height: 32px;
            border-radius: 10px;
            background: linear-gradient(135deg, #10b981 0%, #06b6d4 100%);
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 0 16px rgba(16, 185, 129, 0.35);
        }}
        .brand-icon svg {{ width: 18px; height: 18px; fill: none; stroke: #030712; stroke-width: 2.5; stroke-linecap: round; stroke-linejoin: round; }}
        .brand-title {{ font-size: 14px; font-weight: 800; letter-spacing: 0.8px; text-transform: uppercase; color: var(--text-main); }}
        
        .session-pill {{
            font-size: 11px;
            font-weight: 700;
            padding: 5px 12px;
            border-radius: 999px;
            background: rgba(15, 23, 42, 0.8);
            border: 1px solid var(--border);
            color: var(--text-dim);
            display: flex;
            align-items: center;
            gap: 6px;
            letter-spacing: 0.3px;
        }}
        .session-open {{
            background: rgba(16, 185, 129, 0.12);
            border-color: rgba(16, 185, 129, 0.35);
            color: #34d399;
        }}
        .radar-dot {{
            width: 7px;
            height: 7px;
            border-radius: 50%;
            background: var(--text-muted);
        }}
        .session-open .radar-dot {{
            background: #34d399;
            box-shadow: 0 0 8px #34d399;
            animation: pulse-beacon 1.8s infinite;
        }}
        @keyframes pulse-beacon {{
            0% {{ transform: scale(0.95); box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.7); }}
            70% {{ transform: scale(1.1); box-shadow: 0 0 0 6px rgba(52, 211, 153, 0); }}
            100% {{ transform: scale(0.95); box-shadow: 0 0 0 0 rgba(52, 211, 153, 0); }}
        }}

        /* HERO LIVE TILE */
        .hero-tile {{
            background: var(--surface);
            backdrop-filter: blur(28px) saturate(180%);
            -webkit-backdrop-filter: blur(28px) saturate(180%);
            border: 1px solid var(--border);
            border-radius: 24px;
            padding: 24px 20px 20px;
            margin-bottom: 14px;
            text-align: center;
            position: relative;
            overflow: hidden;
            box-shadow: 0 16px 36px -10px rgba(0, 0, 0, 0.6);
            transition: all 0.4s ease;
        }}
        .hero-tile.pos {{
            border-color: rgba(16, 185, 129, 0.3);
            box-shadow: 0 16px 36px -10px rgba(16, 185, 129, 0.18);
        }}
        .hero-tile.neg {{
            border-color: rgba(244, 63, 94, 0.3);
            box-shadow: 0 16px 36px -10px rgba(244, 63, 94, 0.18);
        }}
        .tile-subtitle {{
            font-size: 11px;
            font-weight: 700;
            text-transform: uppercase;
            letter-spacing: 1.5px;
            color: var(--text-muted);
            margin-bottom: 8px;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
        }}
        .hero-value {{
            font-size: 46px;
            font-weight: 900;
            letter-spacing: -1.5px;
            line-height: 1;
            margin-bottom: 14px;
            font-variant-numeric: tabular-nums;
            transition: color 0.3s;
        }}
        .pos {{ color: #34d399; text-shadow: 0 0 24px rgba(52, 211, 153, 0.35); }}
        .neg {{ color: #fb7185; text-shadow: 0 0 24px rgba(251, 113, 133, 0.35); }}
        .zero {{ color: var(--text-dim); }}

        .metric-badges {{
            display: flex;
            justify-content: center;
            gap: 12px;
            margin-top: 4px;
        }}
        .metric-chip {{
            background: rgba(255, 255, 255, 0.04);
            border: 1px solid rgba(255, 255, 255, 0.06);
            padding: 6px 14px;
            border-radius: 12px;
            font-size: 12px;
            color: var(--text-dim);
            display: flex;
            flex-direction: column;
            gap: 2px;
            min-width: 110px;
        }}
        .metric-chip span {{ font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--text-muted); }}
        .metric-chip b {{ font-size: 14px; font-weight: 800; font-variant-numeric: tabular-nums; }}

        /* BOT CARDS GRID */
        .bots-grid {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 12px;
            margin-bottom: 14px;
        }}
        .bot-card {{
            background: var(--surface);
            backdrop-filter: blur(24px);
            -webkit-backdrop-filter: blur(24px);
            border: 1px solid var(--border);
            border-radius: 20px;
            padding: 16px 14px;
            position: relative;
            overflow: hidden;
            transition: transform 0.2s;
        }}
        .bot-card:active {{ transform: scale(0.98); }}
        .bot-top {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 8px;
        }}
        .bot-tag {{
            font-size: 12px;
            font-weight: 800;
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .bot-beta .bot-tag {{ color: var(--cyan); }}
        .bot-peak .bot-tag {{ color: var(--purple); }}
        .bot-status {{
            font-size: 9px;
            font-weight: 800;
            text-transform: uppercase;
            padding: 2px 7px;
            border-radius: 6px;
            background: rgba(255, 255, 255, 0.05);
            color: var(--text-muted);
        }}
        .bot-live {{
            background: rgba(6, 182, 212, 0.15);
            color: #22d3ee;
            border: 1px solid rgba(6, 182, 212, 0.3);
        }}
        .bot-pnl {{
            font-size: 24px;
            font-weight: 900;
            letter-spacing: -0.5px;
            margin-bottom: 10px;
            font-variant-numeric: tabular-nums;
        }}
        .bot-details {{
            display: flex;
            justify-content: space-between;
            font-size: 11px;
            color: var(--text-muted);
            border-top: 1px solid rgba(255, 255, 255, 0.04);
            padding-top: 8px;
        }}
        .bot-details b {{ color: var(--text-dim); font-weight: 700; }}

        /* OPEN POSITIONS STRIP */
        .positions-card {{
            background: var(--surface);
            backdrop-filter: blur(24px);
            -webkit-backdrop-filter: blur(24px);
            border: 1px solid var(--border);
            border-radius: 20px;
            padding: 16px;
            margin-bottom: 14px;
        }}
        .pos-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 10px;
        }}
        .pos-heading {{
            font-size: 11px;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 1px;
            color: var(--text-muted);
            display: flex;
            align-items: center;
            gap: 6px;
        }}
        .pos-count-badge {{
            background: rgba(255, 255, 255, 0.06);
            padding: 2px 8px;
            border-radius: 10px;
            font-size: 10px;
            font-weight: 700;
            color: var(--text-dim);
        }}
        .pos-list {{ display: flex; flex-direction: column; gap: 8px; }}
        .pos-row {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 10px 12px;
            background: rgba(255, 255, 255, 0.02);
            border: 1px solid rgba(255, 255, 255, 0.03);
            border-radius: 12px;
        }}
        .pos-left {{ display: flex; flex-direction: column; gap: 2px; }}
        .pos-sym-line {{ display: flex; align-items: center; gap: 6px; }}
        .pos-ticker {{ font-size: 14px; font-weight: 800; color: var(--text-main); }}
        .pos-source {{
            font-size: 9px;
            font-weight: 800;
            padding: 1px 5px;
            border-radius: 4px;
            background: rgba(255, 255, 255, 0.08);
            color: var(--text-dim);
        }}
        .pos-meta {{ font-size: 11px; color: var(--text-muted); }}
        .pos-right {{ text-align: right; }}
        .pos-pnl-val {{ font-size: 14px; font-weight: 800; font-variant-numeric: tabular-nums; }}
        .pos-pct {{ font-size: 10px; font-weight: 700; color: var(--text-muted); }}

        /* 1-TAP HOMESCREEN INSTALL BANNER */
        .install-banner {{
            background: linear-gradient(135deg, rgba(16, 185, 129, 0.15) 0%, rgba(6, 182, 212, 0.1) 100%);
            border: 1px solid rgba(16, 185, 129, 0.35);
            border-radius: 18px;
            padding: 14px 16px;
            margin-bottom: 14px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
        }}
        .install-info {{ display: flex; align-items: center; gap: 12px; }}
        .install-icon {{
            width: 36px;
            height: 36px;
            border-radius: 10px;
            background: #10b981;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 18px;
            flex-shrink: 0;
            box-shadow: 0 0 12px rgba(16, 185, 129, 0.4);
        }}
        .install-text {{ font-size: 12px; font-weight: 700; color: var(--text-main); line-height: 1.3; }}
        .install-sub {{ font-size: 10px; font-weight: 500; color: #a7f3d0; }}
        .install-btn {{
            background: #10b981;
            color: #030712;
            border: none;
            padding: 8px 14px;
            border-radius: 10px;
            font-size: 11px;
            font-weight: 800;
            cursor: pointer;
            flex-shrink: 0;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            box-shadow: 0 0 14px rgba(16, 185, 129, 0.4);
        }}

        /* ACTION TOOLBAR */
        .toolbar {{
            display: flex;
            gap: 8px;
            margin-top: 4px;
            margin-bottom: 16px;
        }}
        .tool-btn {{
            flex: 1;
            background: var(--surface);
            border: 1px solid var(--border);
            padding: 10px;
            border-radius: 14px;
            color: var(--text-dim);
            font-size: 11px;
            font-weight: 700;
            cursor: pointer;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
            transition: all 0.2s;
        }}
        .tool-btn:active {{ background: var(--surface-hover); transform: scale(0.97); }}

        .footer {{
            text-align: center;
            font-size: 10px;
            color: var(--text-muted);
            margin-top: auto;
            padding-top: 10px;
            line-height: 1.6;
        }}
        .footer a {{ color: var(--cyan); text-decoration: none; font-weight: 700; }}
    </style>
</head>
<body>
    <div class="ambient-glow" id="ambientGlow"></div>
    <div class="container">
        <!-- Top Nav -->
        <div class="nav-header">
            <div class="brand">
                <div class="brand-icon">
                    <svg viewBox="0 0 24 24"><path d="M3 3v18h18M7 16l4-4 4 4 6-8"/></svg>
                </div>
                <div class="brand-title">ALPHALIVE</div>
            </div>
            <div class="session-pill" id="sessionPill">
                <div class="radar-dot"></div>
                <span id="sessionStatus">CONNECTING</span>
            </div>
        </div>

        <!-- 1-Tap Homescreen Pin Banner -->
        <div class="install-banner" id="installBanner">
            <div class="install-info">
                <div class="install-icon">📲</div>
                <div>
                    <div class="install-text">Pin Live Tile to Homescreen</div>
                    <div class="install-sub">1-Tap standalone widget on your phone</div>
                </div>
            </div>
            <button class="install-btn" id="installBtn" onclick="installHomescreen()">PIN</button>
        </div>

        <!-- HERO LIVE TILE -->
        <div class="hero-tile" id="heroTile">
            <div class="tile-subtitle">
                <span>TOTAL DAY P&L</span>
                <span>•</span>
                <span id="timeSync">SYNCING</span>
            </div>
            <div class="hero-value zero" id="heroValue">$0.00</div>
            <div class="metric-badges">
                <div class="metric-chip">
                    <span>Realized (day)</span>
                    <b id="realizedVal" class="zero">$0.00</b>
                </div>
                <div class="metric-chip">
                    <span>Unrealized</span>
                    <b id="unrealizedVal" class="zero">$0.00</b>
                </div>
                <div class="metric-chip">
                    <span>Open Positions</span>
                    <b id="openPosVal" style="color: var(--text-main);">0</b>
                </div>
            </div>
        </div>

        <!-- BOTS GRID -->
        <div class="bots-grid">
            <!-- Betadesk -->
            <div class="bot-card bot-beta">
                <div class="bot-top">
                    <div class="bot-tag">🤖 Betadesk</div>
                    <div class="bot-status" id="betaBadge">OFFLINE</div>
                </div>
                <div class="bot-pnl zero" id="betaPnlVal">$0.00</div>
                <div class="bot-details">
                    <span>Pos: <b id="betaPosVal">0</b></span>
                    <span>Win: <b id="betaWinVal">0%</b></span>
                </div>
            </div>

            <!-- Peak -->
            <div class="bot-card bot-peak">
                <div class="bot-top">
                    <div class="bot-tag">⚡ Peak</div>
                    <div class="bot-status" id="peakBadge">OFFLINE</div>
                </div>
                <div class="bot-pnl zero" id="peakPnlVal">$0.00</div>
                <div class="bot-details">
                    <span>Pos: <b id="peakPosVal">0</b></span>
                    <span>Win: <b id="peakWinVal">0%</b></span>
                </div>
            </div>
        </div>

        <!-- OPEN POSITIONS -->
        <div class="positions-card">
            <div class="pos-header">
                <div class="pos-heading">
                    <span>LIVE POSITIONS</span>
                    <span class="pos-count-badge" id="posCountBadge">0</span>
                </div>
            </div>
            <div class="pos-list" id="positionsList">
                <div style="text-align: center; padding: 14px; font-size: 11px; color: var(--text-muted);">
                    No open positions • Bots idle
                </div>
            </div>
        </div>

        <!-- TOOLBAR -->
        <div class="toolbar">
            <button class="tool-btn" onclick="forceRefresh()">
                <span>🔄</span>
                <span>Refresh</span>
            </button>
            <button class="tool-btn" onclick="triggerTestTile()">
                <span>🔔</span>
                <span>Test Lock Screen</span>
            </button>
        </div>

        <!-- FOOTER -->
        <div class="footer">
            <div>AlphaDesk Live Trading Stream • NYSE 9:00 AM – 4:30 PM ET</div>
            <a href="https://ntfy.sh/{topic}" target="_blank">🔔 Ntfy Topic: {topic}</a>
        </div>
    </div>

    <script>
        let deferredPrompt;
        window.addEventListener('beforeinstallprompt', (e) => {{
            e.preventDefault();
            deferredPrompt = e;
            const banner = document.getElementById('installBanner');
            if (banner) banner.style.display = 'flex';
        }});

        function installHomescreen() {{
            if (deferredPrompt) {{
                deferredPrompt.prompt();
                deferredPrompt.userChoice.then((choice) => {{
                    if (choice.outcome === 'accepted') {{
                        document.getElementById('installBanner').style.display = 'none';
                    }}
                    deferredPrompt = null;
                }});
            }} else {{
                alert('To Pin to Homescreen:\\n\\n1. Tap the 3 dots (⋮) in your browser.\\n2. Tap "Add to Home screen" or "Install App".\\n3. The trendy live tile will appear on your desktop!');
            }}
        }}

        function fmt(n) {{
            const s = n > 0 ? "+$" : (n < 0 ? "-$" : "$");
            return s + Math.abs(n).toLocaleString('en-US', {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
        }}

        function getCls(n) {{
            if (n > 0.001) return 'pos';
            if (n < -0.001) return 'neg';
            return 'zero';
        }}

        async function updateData() {{
            try {{
                const res = await fetch('/api/pnl');
                const d = await res.json();

                // Hero P&L
                const heroEl = document.getElementById('heroValue');
                const heroTile = document.getElementById('heroTile');
                const ambient = document.getElementById('ambientGlow');
                const cls = getCls(d.total_day_pnl);

                heroEl.innerText = fmt(d.total_day_pnl);
                heroEl.className = 'hero-value ' + cls;
                heroTile.className = 'hero-tile ' + (cls !== 'zero' ? cls : '');
                
                if (d.total_day_pnl < -0.001) {{
                    ambient.className = 'ambient-glow down';
                }} else {{
                    ambient.className = 'ambient-glow';
                }}

                // Metric chips
                const rEl = document.getElementById('realizedVal');
                const uEl = document.getElementById('unrealizedVal');
                rEl.innerText = fmt(d.total_realized_pnl);
                rEl.className = getCls(d.total_realized_pnl);
                uEl.innerText = fmt(d.total_unrealized_pnl);
                uEl.className = getCls(d.total_unrealized_pnl);
                document.getElementById('openPosVal').innerText = d.total_positions_count;

                // Session
                const pill = document.getElementById('sessionPill');
                const statusSpan = document.getElementById('sessionStatus');
                if (d.market_open) {{
                    pill.className = 'session-pill session-open';
                    statusSpan.innerText = 'NYSE ACTIVE';
                }} else {{
                    pill.className = 'session-pill';
                    statusSpan.innerText = d.market_status_text.toUpperCase();
                }}

                // Betadesk
                const b = d.betadesk;
                const bPnl = document.getElementById('betaPnlVal');
                bPnl.innerText = fmt(b.day_pnl);
                bPnl.className = 'bot-pnl ' + getCls(b.day_pnl);
                document.getElementById('betaPosVal').innerText = b.positions_count;
                document.getElementById('betaWinVal').innerText = b.win_rate + '%';
                const bBadge = document.getElementById('betaBadge');
                bBadge.innerText = b.online ? 'LIVE' : 'OFFLINE';
                bBadge.className = 'bot-status ' + (b.online ? 'bot-live' : '');

                // Peak
                const p = d.betadesk_peak;
                const pPnl = document.getElementById('peakPnlVal');
                pPnl.innerText = fmt(p.day_pnl);
                pPnl.className = 'bot-pnl ' + getCls(p.day_pnl);
                document.getElementById('peakPosVal').innerText = p.positions_count;
                document.getElementById('peakWinVal').innerText = p.win_rate + '%';
                const pBadge = document.getElementById('peakBadge');
                pBadge.innerText = p.online ? 'LIVE' : 'OFFLINE';
                pBadge.className = 'bot-status ' + (p.online ? 'bot-live' : '');

                // Open positions
                const allPos = [
                    ...(b.positions || []).map(x => ({{...x, bot: 'Beta'}})),
                    ...(p.positions || []).map(x => ({{...x, bot: 'Peak'}}))
                ];
                document.getElementById('posCountBadge').innerText = allPos.length;
                const pList = document.getElementById('positionsList');
                if (allPos.length === 0) {{
                    pList.innerHTML = '<div style="text-align: center; padding: 14px; font-size: 11px; color: var(--text-muted);">No open positions • Bots idle</div>';
                }} else {{
                    pList.innerHTML = allPos.map(x => `
                        <div class="pos-row">
                            <div class="pos-left">
                                <div class="pos-sym-line">
                                    <span class="pos-ticker">${{x.symbol}}</span>
                                    <span class="pos-source">${{x.bot}}</span>
                                </div>
                                <div class="pos-meta">${{x.side}} ${{x.qty}} @ ${{x.avg_entry_price ?? x.entry_price ?? x.cost_basis ?? '0'}}</div>
                            </div>
                            <div class="pos-right">
                                <div class="pos-pnl-val ${{getCls(x.unrealized_pnl)}}">${{fmt(x.unrealized_pnl || 0)}}</div>
                                <div class="pos-pct">${{x.unrealized_pnl_pct != null ? Number(x.unrealized_pnl_pct).toFixed(2) + '%' : ''}}</div>
                            </div>
                        </div>
                    `).join('');
                }}

                document.getElementById('timeSync').innerText = (d.timestamp.split(' ')[1] || 'NOW') + ' ' + (d.timestamp.split(' ')[2] || 'ET');
            }} catch (err) {{
                document.getElementById('sessionStatus').innerText = 'OFFLINE';
            }}
        }}

        function hubHeaders() {{
            const t = new URLSearchParams(location.search).get('token') || localStorage.getItem('pnlHubToken') || '';
            return t ? {{'X-PNL-Hub-Token': t}} : {{}};
        }}
        async function forceRefresh() {{
            await fetch('/api/force-update', {{headers: hubHeaders()}});
            await updateData();
        }}

        async function triggerTestTile() {{
            const btn = event.currentTarget;
            btn.style.opacity = '0.5';
            await fetch('/api/test-tile', {{headers: hubHeaders()}});
            setTimeout(() => {{ btn.style.opacity = '1'; }}, 1000);
        }}

        setInterval(updateData, 3500);
        updateData();
    </script>
</body>
</html>
"""
# =============================================================================

# =============================================================================
# BACKGROUND SCHEDULER
# =============================================================================
async def background_scheduler():
    """Background polling loop that checks market hours and aggregates."""
    while True:
        try:
            await aggregator.update()
        except Exception as e:
            pass
        
        is_open, _ = aggregator.is_market_open()
        sleep_sec = CONFIG["poll_interval_open_sec"] if is_open else CONFIG["poll_interval_closed_sec"]
        await asyncio.sleep(sleep_sec)

# Startup is handled by the lifespan handler above (on_event is deprecated).

if __name__ == "__main__":
    uvicorn.run("pnl_hub:app", host=CONFIG["host"], port=CONFIG["port"], log_level="warning")
