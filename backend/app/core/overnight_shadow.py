"""Shadow-only overnight candidate tracking (2026-12-11).

Sai confirmed: close everything at market close; no real overnight
holding. Strategies, expectancy priors and peak harvesting are intraday
models, and overnight gap/earnings/borrow risk is unmodeled.

This tracker builds the evidence base for a possible future overnight
sleeve without taking the risk: at EOD flatten, strong winning positions
(cur_r >= 1R) are recorded as hypothetical overnight candidates, then
scored at the next session's first observed price (next-open proxy) and
through the next session (last observed price + overnight MFE/MAE), all
in incremental R versus the EOD flatten exit. The self-upgrade loop can
later judge whether an overnight sleeve earns promotion; nothing here
ever holds a real position overnight.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime


def _cur_r(pos) -> tuple[float, float]:
    """(current R, risk per share) with sane fallbacks."""
    entry = float(pos.avg_entry_price or 0.0)
    px = float(pos.market_price or 0.0)
    risk = float(getattr(pos, "initial_risk", None) or 0.0)
    if risk <= 0 and getattr(pos, "stop_loss", None):
        risk = abs(entry - float(pos.stop_loss))
    if risk <= 0:
        risk = abs(entry) * 0.01
    if entry <= 0 or px <= 0 or risk <= 0:
        return 0.0, risk
    direction = 1.0 if pos.qty > 0 else -1.0
    return direction * (px - entry) / risk, risk


class OvernightShadowTracker:
    """Virtual overnight outcomes for EOD-flattened strong winners."""

    def __init__(self, min_cur_r: float = 1.0, max_candidates: int = 500) -> None:
        self.min_cur_r = float(min_cur_r)
        self.max_candidates = int(max_candidates)
        self.candidates: list[dict] = []
        self.resolved: deque[dict] = deque(maxlen=1000)

    def record_eod(self, positions, session, now: datetime | None = None,
                   peak_r_by_symbol: dict | None = None) -> list[dict]:
        """Record strong winners about to be flattened. Returns new rows."""
        session_s = str(session)
        seen = {(c["session"], c["symbol"]) for c in self.candidates}
        seen |= {(c["session"], c["symbol"]) for c in self.resolved}
        out = []
        for pos in positions or []:
            if not pos.qty:
                continue
            symbol = pos.symbol.upper()
            if (session_s, symbol) in seen:
                continue
            cur_r, risk = _cur_r(pos)
            peak_r = float((peak_r_by_symbol or {}).get(symbol, cur_r) or cur_r)
            if cur_r < self.min_cur_r:
                continue
            row = {
                "session": session_s, "symbol": symbol,
                "strategy": getattr(pos, "strategy", "manual") or "manual",
                "side": "long" if pos.qty > 0 else "short",
                "qty": abs(float(pos.qty)),
                "entry_price": float(pos.avg_entry_price),
                "eod_price": float(pos.market_price),
                "risk_per_share": risk,
                "cur_r": round(cur_r, 3), "peak_r": round(peak_r, 3),
                "recorded_at": now.isoformat() if now else None,
                "next_open_price": None, "next_open_r": None,
                "next_day_last_price": None, "next_day_r": None,
                "overnight_mfe_r": None, "overnight_mae_r": None,
                "scored_session": None,
            }
            self.candidates.append(row)
            out.append(row)
        if len(self.candidates) > self.max_candidates:
            self.candidates = self.candidates[-self.max_candidates:]
        return out

    def observe(self, symbol: str, price: float, session,
                now: datetime | None = None) -> list[dict]:
        """Score candidates from prior sessions at an observed price.

        First observation in a later session = next-open proxy; later
        observations update next-day last/MFE/MAE (incremental R vs the
        EOD flatten price, so positive means holding would have beaten
        flattening).
        """
        if not price or price <= 0:
            return []
        session_s = str(session)
        out = []
        for c in self.candidates:
            if c["symbol"] != symbol.upper() or c["session"] >= session_s:
                continue
            direction = 1.0 if c["side"] == "long" else -1.0
            inc_r = direction * (float(price) - c["eod_price"]) / c["risk_per_share"]
            if c["next_open_price"] is None:
                c["next_open_price"] = float(price)
                c["next_open_r"] = round(inc_r, 3)
                c["scored_session"] = session_s
            c["next_day_last_price"] = float(price)
            c["next_day_r"] = round(inc_r, 3)
            c["overnight_mfe_r"] = round(
                max(inc_r, c["overnight_mfe_r"] if c["overnight_mfe_r"] is not None else inc_r), 3)
            c["overnight_mae_r"] = round(
                min(inc_r, c["overnight_mae_r"] if c["overnight_mae_r"] is not None else inc_r), 3)
            out.append(c)
        return out

    def finalize_before(self, session) -> list[dict]:
        """Move candidates scored in sessions before `session` to resolved."""
        session_s = str(session)
        done = [c for c in self.candidates
                if c["scored_session"] and c["scored_session"] < session_s]
        for c in done:
            self.resolved.append(c)
        if done:
            done_ids = {id(c) for c in done}
            self.candidates = [c for c in self.candidates if id(c) not in done_ids]
        return done

    def summary(self) -> dict:
        rows = list(self.resolved) + [c for c in self.candidates
                                      if c["next_open_r"] is not None]
        def _avg(key, subset):
            vals = [r[key] for r in subset if r.get(key) is not None]
            return round(sum(vals) / len(vals), 3) if vals else None
        by: dict[str, list[dict]] = {}
        for r in rows:
            by.setdefault(r["strategy"], []).append(r)
        return {
            "open_candidates": len(self.candidates),
            "scored": len(rows),
            "avg_next_open_r": _avg("next_open_r", rows),
            "avg_next_day_r": _avg("next_day_r", rows),
            "next_open_win_rate": (
                round(sum(1 for r in rows if (r["next_open_r"] or 0) > 0) / len(rows), 3)
                if rows else None),
            "by_strategy": {
                k: {"n": len(v), "avg_next_open_r": _avg("next_open_r", v),
                    "avg_next_day_r": _avg("next_day_r", v)}
                for k, v in by.items()},
            "recent": rows[-20:],
        }

    def to_state(self) -> dict:
        return {"candidates": list(self.candidates),
                "resolved": list(self.resolved)}

    def load_state(self, data) -> None:
        if not isinstance(data, dict):
            return
        cands = data.get("candidates")
        if isinstance(cands, list):
            self.candidates = [c for c in cands if isinstance(c, dict)][-self.max_candidates:]
        resolved = data.get("resolved")
        if isinstance(resolved, list):
            self.resolved = deque(
                (c for c in resolved if isinstance(c, dict)), maxlen=1000)
