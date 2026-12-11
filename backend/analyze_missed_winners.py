"""Forensic missed-winner analysis for one session's closed trades.

Parameterized (the old version hardcoded a Windows DB path, a fixed date
and port 8788, and ran on import):

    python analyze_missed_winners.py [--db PATH] [--date YYYY-MM-DD]
        [--host 127.0.0.1] [--port 8742] [--timeout 10] [--limit 300]

Part 1 measures post-exit excursion using only bars strictly after each
trade's exit (the old version used the whole session, so pre-exit highs
counted as "missed"). Risk per share comes from the trade's stored
``initial_risk_per_share`` when present.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path

import pandas as pd

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "alphadesk.db"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DEFAULT_DB),
                        help="path to alphadesk.db")
    parser.add_argument("--date", default=date.today().isoformat(),
                        help="session date YYYY-MM-DD (default: today)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8742,
                        help="backend API port (default: 8742)")
    parser.add_argument("--timeout", type=float, default=10.0,
                        help="HTTP timeout seconds")
    parser.add_argument("--limit", type=int, default=300,
                        help="bars/logs to fetch per request")
    return parser.parse_args(argv)


def _get_json(url: str, timeout: float):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def get_bars(base: str, symbol: str, limit: int, timeout: float) -> list[dict]:
    try:
        qs = urllib.parse.urlencode(
            {"symbol": symbol, "timeframe": "1Min", "limit": limit})
        data = _get_json(f"{base}/api/bars?{qs}", timeout)
        return data.get("bars", [])
    except Exception:  # noqa: BLE001 - analysis script, fail soft per symbol
        return []


def _exit_epoch(trade: dict) -> float | None:
    raw = trade.get("exit_at")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def bars_after_exit(bars: list[dict], trade: dict) -> list[dict]:
    """Bars strictly after the trade's exit (bar ``t`` is epoch seconds)."""
    exit_ts = _exit_epoch(trade)
    if exit_ts is None:
        return []
    return [b for b in bars if float(b.get("t", 0)) > exit_ts]


def risk_per_share(trade: dict) -> float:
    """Initial risk/share: stored value first, then derive from R, else 1%."""
    stored = trade.get("initial_risk_per_share")
    if stored:
        try:
            value = float(stored)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    entry_px = float(trade["entry_price"])
    exit_px = float(trade["exit_price"])
    r_mult = float(trade.get("r_multiple") or 0.0)
    if r_mult != 0 and exit_px != entry_px:
        return abs((exit_px - entry_px) / r_mult)
    return entry_px * 0.01


def load_trades(db_path: str, day: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    try:
        trades_df = pd.read_sql(
            "SELECT * FROM trades WHERE exit_at LIKE ? ORDER BY exit_at ASC",
            conn, params=(f"{day}%",))
    finally:
        conn.close()
    return [json.loads(p) for p in trades_df["payload"]]


def analyze_trades(trades: list[dict], base: str, limit: int, timeout: float) -> None:
    print("=" * 90)
    print("PART 1: MISSED R / RUNNER POTENTIAL ON CLOSED TRADES (post-exit bars only)")
    print("=" * 90)
    for t in trades:
        sym, side = t["symbol"], t["side"]
        entry_px, exit_px = float(t["entry_price"]), float(t["exit_price"])
        realized_pnl = float(t["pnl"])
        r_mult = float(t.get("r_multiple") or 0.0)
        qty = float(t["qty"])
        exit_reason = str(t.get("exit_reason", ""))[:60]
        risk = risk_per_share(t)

        bars = bars_after_exit(get_bars(base, sym, limit, timeout), t)
        if not bars:
            print(f"{sym} ({side}): No post-exit bars | Realized PnL: "
                  f"${realized_pnl:+.2f} ({r_mult:+.2f}R)")
            continue
        curr_px = bars[-1]["c"]
        if side == "long":
            extreme = max(b["h"] for b in bars)
            mfe_r = (extreme - entry_px) / risk if risk > 0 else 0.0
            missed_pnl = (extreme - exit_px) * qty
            label = "Post-exit Peak High"
        else:
            extreme = min(b["l"] for b in bars)
            mfe_r = (entry_px - extreme) / risk if risk > 0 else 0.0
            missed_pnl = (exit_px - extreme) * qty
            label = "Post-exit Peak Low "
        missed_r = mfe_r - r_mult
        print(f"\n{sym:5s} | {side.upper():5s} | Qty: {qty:5g} | Entry: "
              f"${entry_px:7.2f} | Exit: ${exit_px:7.2f} | Current: ${curr_px:7.2f}")
        print(f"  Realized: ${realized_pnl:+8.2f} ({r_mult:+.2f}R) | Exit Reason: {exit_reason}")
        print(f"  {label}: ${extreme:.2f} -> Max Potential: +{mfe_r:.2f}R")
        if missed_r > 0.3:
            print(f"  >>> MISSED RUNNER MOVE: +{missed_r:.2f}R left on table (~${missed_pnl:+,.2f})!")
        else:
            print(f"  [Good Exit] Little to no upside left after exit (diff: {missed_r:+.2f}R)")


def analyze_rejections(base: str, limit: int, timeout: float) -> None:
    print("\n" + "=" * 90)
    print("PART 2: FORENSIC AUDIT OF REJECTIONS (TRAP DODGED VS. MISSED WINNER)")
    print("=" * 90)
    try:
        logs = _get_json(f"{base}/api/logs?limit={limit}", timeout)
    except Exception:  # noqa: BLE001
        logs = []
    rejections = [entry for entry in logs
                  if "GEMINI REJECTED" in entry.get("message", "")
                  or "risk rejected" in entry.get("message", "")]
    print(f"Total rejection events captured in logs: {len(rejections)}")
    seen = set()
    for r in rejections:
        msg, ts = r["message"], r["ts"][:19]
        m = re.search(r"(?:GEMINI REJECTED|risk rejected)\s+([A-Z0-9]+)\s+([a-z0-9_]+)?:\s*(.*)", msg)
        if not m:
            m2 = re.search(r"([A-Z0-9]+):\s*risk rejected\s+([a-z0-9_]+)\s*--\s*(.*)", msg)
            if not m2:
                continue
            sym, strat, reason = m2.group(1), m2.group(2), m2.group(3)
        else:
            sym, strat, reason = m.group(1), m.group(2) or "unknown", m.group(3)
        key = (sym, strat, ts[:16])
        if key in seen:
            continue
        seen.add(key)
        bars = get_bars(base, sym, limit, timeout)
        if not bars:
            continue
        print(f"\n[{ts}] REJECTED: {sym} ({strat})")
        print(f"  Reason: {reason[:80]}")
        print(f"  Session Stats: Day Open: ${bars[0]['o']:.2f} | Current: "
              f"${bars[-1]['c']:.2f} | High: ${max(b['h'] for b in bars):.2f} | "
              f"Low: ${min(b['l'] for b in bars):.2f}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base = f"http://{args.host}:{args.port}"
    trades = load_trades(args.db, args.date)
    analyze_trades(trades, base, args.limit, args.timeout)
    analyze_rejections(base, args.limit, args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
