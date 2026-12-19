"""Shadow-only 5-minute Stocks-in-Play ORB tracker (Zarattini/Barbon/Aziz 2024).

Pure virtual evaluation -- NEVER places orders, NEVER touches broker/risk/portfolio.
Builds an honest out-of-sample evidence base comparing the academic 5-minute
opening-range breakout sleeve (top RVOL names, tight 10% ATR14 stop, held to EOD
with dynamic early-close awareness and explicit 1bp / 5bp+fees cost stress)
against BetaDesk's live 15-minute ORB entries.
"""

from __future__ import annotations

import math
from collections import deque
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.clock import EARLY_CLOSE, MARKET_CLOSE, nyse_early_close

ET = ZoneInfo("America/New_York")


def _fin(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


class SipOrbShadowTracker:
    """Virtual 5-minute opening-range breakout sleeve with RVOL & cost-stress scoring."""

    def __init__(
        self,
        min_rvol: float = 2.0,
        stop_atr_frac: float = 0.10,
        max_resolved: int = 1000,
    ) -> None:
        self.min_rvol = max(0.0, _fin(min_rvol, 2.0))
        self.stop_atr_frac = max(0.02, _fin(stop_atr_frac, 0.10))
        self.max_resolved = max(10, int(max_resolved))
        # {symbol: [total_first_5m_vol, ...]} from up to 14 prior sessions
        self._vol_history: dict[str, list[float]] = {}
        # {(session, symbol): {"high": h, "low": l, "vol": v, "bars": int, "atr_proxy": a}}
        self._opening: dict[tuple[str, str], dict[str, Any]] = {}
        # {(session, symbol): open virtual trade dict}
        self._active: dict[tuple[str, str], dict[str, Any]] = {}
        self.resolved: deque[dict[str, Any]] = deque(maxlen=self.max_resolved)
        self._last_session: str | None = None

    @staticmethod
    def _eod_close_et(session_date) -> time:  # noqa: ANN001
        close_t = EARLY_CLOSE if nyse_early_close(session_date) else MARKET_CLOSE
        dt = datetime(session_date.year, session_date.month, session_date.day,
                      close_t.hour, close_t.minute, tzinfo=ET)
        return (dt - timedelta(minutes=5)).time()

    def _rvol_for(self, symbol: str, opening_vol: float) -> float | None:
        hist = self._vol_history.get(symbol, [])
        if not hist or opening_vol <= 0:
            return None
        baseline = sum(hist) / len(hist)
        if baseline <= 0:
            return None
        return opening_vol / baseline

    def _close_trade(
        self, trade: dict[str, Any], exit_px: float, exit_reason: str, ts_iso: str,
    ) -> dict[str, Any]:
        entry = _fin(trade["entry_price"])
        unit = _fin(trade["unit_risk"])
        d = 1.0 if trade["side"] == "long" else -1.0
        gross = d * (exit_px - entry)
        cost_1bp = (entry + exit_px) * 0.0001
        cost_5bp = (entry + exit_px) * 0.0005 + 0.007
        row = {
            **trade,
            "exit_price": round(exit_px, 4),
            "exit_reason": exit_reason,
            "closed_at": ts_iso,
            "gross_r": round(gross / unit, 4) if unit > 0 else 0.0,
            "net_r_1bp": round((gross - cost_1bp) / unit, 4) if unit > 0 else 0.0,
            "net_r_5bp_fees": round((gross - cost_5bp) / unit, 4) if unit > 0 else 0.0,
        }
        self.resolved.append(row)
        return row

    def finalize_session(self, session_key: str, ts_iso: str = "") -> list[dict[str, Any]]:
        """Close any remaining virtual positions from `session_key` and bank opening vols."""
        closed: list[dict[str, Any]] = []
        for key in list(self._active):
            if key[0] == session_key:
                tr = self._active.pop(key)
                px = _fin(tr.get("last_price"), _fin(tr["entry_price"]))
                closed.append(self._close_trade(tr, px, "session_close", ts_iso))
        for key in list(self._opening):
            if key[0] == session_key:
                op = self._opening.pop(key)
                if op.get("bars", 0) >= 5 and _fin(op.get("vol")) > 0:
                    hist = self._vol_history.setdefault(key[1], [])
                    hist.append(float(op["vol"]))
                    if len(hist) > 14:
                        del hist[:-14]
        return closed

    def observe_bar(
        self,
        symbol: str,
        ts: datetime,
        open_px: float,
        high_px: float,
        low_px: float,
        close_px: float,
        volume: float,
        daily_atr_proxy: float | None = None,
    ) -> dict[str, Any] | None:
        """Observe one completed 1-minute regular-session bar. Returns resolved row if closed."""
        if not symbol or ts is None:
            return None
        o = _fin(open_px)
        h = _fin(high_px)
        lo = _fin(low_px)
        c = _fin(close_px)
        v = max(0.0, _fin(volume))
        if min(o, h, lo, c) <= 0:
            return None
        aware = ts if getattr(ts, "tzinfo", None) is not None else ts.replace(tzinfo=UTC)
        et = aware.astimezone(ET)
        t = et.time()
        session_d = et.date()
        session_key = session_d.isoformat()
        sym = symbol.upper()

        if self._last_session is not None and session_key > self._last_session:
            self.finalize_session(self._last_session, ts_iso=aware.isoformat())
        self._last_session = session_key

        if t < time(9, 30):
            return None

        key = (session_key, sym)
        # 1) Build 5-minute opening range: bars starting 09:30..09:34 ET
        if t < time(9, 35):
            op = self._opening.get(key)
            if op is None:
                op = {"high": h, "low": lo, "vol": v, "bars": 1, "atr_proxy": _fin(daily_atr_proxy)}
                self._opening[key] = op
            else:
                op["high"] = max(op["high"], h)
                op["low"] = min(op["low"], lo)
                op["vol"] += v
                op["bars"] += 1
                if daily_atr_proxy and _fin(daily_atr_proxy) > 0:
                    op["atr_proxy"] = _fin(daily_atr_proxy)
            return None

        # 2) Manage existing virtual trade (stop -> EOD close)
        if key in self._active:
            tr = self._active[key]
            tr["last_price"] = c
            d = 1.0 if tr["side"] == "long" else -1.0
            stop_px = _fin(tr["stop_loss"])
            hit_stop = (lo <= stop_px) if d > 0 else (h >= stop_px)
            if hit_stop:
                fill_px = min(stop_px, o) if d > 0 else max(stop_px, o)
                self._active.pop(key)
                return self._close_trade(tr, fill_px, "stop_loss", aware.isoformat())
            if t >= self._eod_close_et(session_d):
                self._active.pop(key)
                return self._close_trade(tr, c, "eod_close", aware.isoformat())
            return None

        # 3) Evaluate virtual breakout entry once per symbol/session (09:35..10:30 ET)
        if t >= time(10, 30):
            return None
        op = self._opening.get(key)
        if op is None or op.get("entered") or op.get("bars", 0) < 5:
            return None
        rvol = self._rvol_for(sym, _fin(op["vol"]))
        if rvol is not None and rvol < self.min_rvol:
            return None  # wait/skip low relative-volume names (paper requires RVOL >= 2x)
        side: str | None = None
        if c > _fin(op["high"]):
            side = "long"
        elif c < _fin(op["low"]):
            side = "short"
        if side is None:
            return None
        atr_proxy = _fin(daily_atr_proxy) or _fin(op.get("atr_proxy"))
        if atr_proxy <= 0:
            atr_proxy = max(_fin(op["high"]) - _fin(op["low"]), c * 0.01) * 3.0
        unit_risk = max(self.stop_atr_frac * atr_proxy, c * 0.002)
        d = 1.0 if side == "long" else -1.0
        stop_px = c - d * unit_risk
        op["entered"] = True
        self._active[key] = {
            "session": session_key,
            "symbol": sym,
            "side": side,
            "entry_at": aware.isoformat(),
            "entry_price": round(c, 4),
            "stop_loss": round(stop_px, 4),
            "unit_risk": round(unit_risk, 4),
            "or_high": round(_fin(op["high"]), 4),
            "or_low": round(_fin(op["low"]), 4),
            "rvol_5m": round(rvol, 3) if rvol is not None else None,
            "last_price": c,
        }
        return None

    def to_state(self) -> dict[str, Any]:
        return {
            "min_rvol": self.min_rvol,
            "stop_atr_frac": self.stop_atr_frac,
            "last_session": self._last_session,
            "vol_history": dict(self._vol_history),
            "active": [dict(v) for v in self._active.values()],
            "resolved": list(self.resolved),
        }

    def load_state(self, state: Any) -> None:
        if not isinstance(state, dict):
            return
        self._last_session = state.get("last_session")
        vh = state.get("vol_history")
        if isinstance(vh, dict):
            self._vol_history = {
                str(k).upper(): [float(x) for x in v[-14:] if math.isfinite(_fin(x, float("nan")))]
                for k, v in vh.items() if isinstance(v, list)
            }
        self._active.clear()
        for row in state.get("active") or []:
            if isinstance(row, dict) and row.get("session") and row.get("symbol"):
                self._active[(str(row["session"]), str(row["symbol"]).upper())] = dict(row)
        self.resolved.clear()
        for row in state.get("resolved") or []:
            if isinstance(row, dict):
                self.resolved.append(dict(row))

    def summary(self) -> dict[str, Any]:
        rows = list(self.resolved)
        n = len(rows)
        if n == 0:
            return {
                "resolved": 0, "active": len(self._active),
                "win_rate_pct": None, "avg_gross_r": None,
                "avg_net_r_1bp": None, "avg_net_r_5bp_fees": None,
            }
        wins = sum(1 for r in rows if _fin(r.get("gross_r")) > 0)
        return {
            "resolved": n,
            "active": len(self._active),
            "win_rate_pct": round(100.0 * wins / n, 1),
            "avg_gross_r": round(sum(_fin(r.get("gross_r")) for r in rows) / n, 4),
            "avg_net_r_1bp": round(sum(_fin(r.get("net_r_1bp")) for r in rows) / n, 4),
            "avg_net_r_5bp_fees": round(sum(_fin(r.get("net_r_5bp_fees")) for r in rows) / n, 4),
        }
