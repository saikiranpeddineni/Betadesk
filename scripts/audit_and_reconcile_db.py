"""Read-only forensic database & reconciliation audit script (safe by default).

Reports:
  1. Exact duplicate trade rows in data/alphadesk.db (e.g. 2026-11-06: 24 rows, +$377.36)
  2. Rows present in backup DBs (e.g. alphadesk.backup-pre-nov5-fix.db) missing from main DB
  3. Orders stuck in 'submitted' status (candidates for broker read-back sync)
  4. Quarantined fills in app_settings ('paper:quarantined_fills')
  5. Optional summary of scratch/evidence_20261219 broker-vs-bot reconciliation gap

Run read-only:
    .venv/Scripts/python.exe scripts/audit_and_reconcile_db.py

No database writes are performed unless --dedupe-apply is explicitly passed
(which creates a timestamped backup first).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "alphadesk.db"


def find_exact_duplicates(conn: sqlite3.Connection, mode: str = "paper") -> list[tuple]:
    rows = conn.execute(
        "SELECT id, exit_at, symbol, pnl, payload FROM trades WHERE mode=? ORDER BY rowid",
        (mode,),
    ).fetchall()
    seen: dict[tuple, str] = {}
    dups: list[tuple] = []
    for rid, exit_at, symbol, pnl, payload in rows:
        p = json.loads(payload)
        key = (
            mode,
            str(symbol),
            str(p.get("side", "")),
            str(p.get("strategy", "")),
            str(p.get("entry_at", "")),
            str(p.get("exit_at", exit_at)),
            round(float(p.get("qty", 0.0) or 0.0), 6),
            round(float(p.get("entry_price", 0.0) or 0.0), 4),
            round(float(p.get("exit_price", 0.0) or 0.0), 4),
            round(float(pnl), 2),
        )
        if key in seen:
            dups.append((rid, seen[key], symbol, exit_at, float(pnl)))
        else:
            seen[key] = rid
    return dups


def find_backup_only_rows(main_conn: sqlite3.Connection, mode: str = "paper") -> dict[str, list[tuple]]:
    main_ids = {r[0] for r in main_conn.execute("SELECT id FROM trades WHERE mode=?", (mode,)).fetchall()}
    out: dict[str, list[tuple]] = {}
    for bk in sorted((ROOT / "data").glob("alphadesk.backup*.db")):
        bc = sqlite3.connect(f"file:{bk.as_posix()}?mode=ro", uri=True)
        try:
            rows = bc.execute(
                "SELECT id, symbol, json_extract(payload,'$.entry_at'), "
                "json_extract(payload,'$.exit_at'), pnl FROM trades WHERE mode=?",
                (mode,),
            ).fetchall()
            missing = [r for r in rows if r[0] not in main_ids]
            if missing:
                out[bk.name] = missing
        finally:
            bc.close()
    return out


def audit(db_path: Path = DB_PATH, mode: str = "paper", dedupe_apply: bool = False) -> dict:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        total_trades, total_pnl = conn.execute(
            "SELECT COUNT(*), COALESCE(ROUND(SUM(pnl), 2), 0.0) FROM trades WHERE mode=?",
            (mode,),
        ).fetchone()
        dups = find_exact_duplicates(conn, mode=mode)
        dup_pnl = round(sum(d[4] for d in dups), 2)
        dup_by_day: dict[str, int] = defaultdict(int)
        for d in dups:
            dup_by_day[str(d[3])[:10]] += 1
        backup_missing = find_backup_only_rows(conn, mode=mode)
        order_status = dict(
            conn.execute(
                "SELECT COALESCE(json_extract(payload,'$.status'), 'unknown'), COUNT(*) "
                "FROM orders WHERE mode=? GROUP BY 1",
                (mode,),
            ).fetchall()
        )
        qf_row = conn.execute(
            "SELECT value FROM app_settings WHERE key=?",
            (f"{mode}:quarantined_fills",),
        ).fetchone()
        quarantined_count = len(json.loads(qf_row[0])) if qf_row and qf_row[0] else 0
    finally:
        conn.close()

    report = {
        "db_path": str(db_path),
        "mode": mode,
        "total_trades": total_trades,
        "total_pnl": total_pnl,
        "duplicate_count": len(dups),
        "duplicate_pnl_overstated": dup_pnl,
        "duplicate_by_day": dict(dup_by_day),
        "backup_only": {
            k: {"count": len(v), "pnl": round(sum(x[4] for x in v), 2)}
            for k, v in backup_missing.items()
        },
        "order_status_counts": order_status,
        "quarantined_fill_count": quarantined_count,
    }

    if dedupe_apply and dups:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_path = db_path.with_name(f"{db_path.stem}.backup-pre-dedupe-{stamp}{db_path.suffix}")
        shutil.copy2(db_path, backup_path)
        rw = sqlite3.connect(str(db_path))
        try:
            rw.executemany("DELETE FROM trades WHERE id=?", [(d[0],) for d in dups])
            rw.commit()
        finally:
            rw.close()
        report["backup_created"] = str(backup_path)
        report["deleted_duplicates"] = len(dups)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit BetaDesk SQLite trade/order integrity.")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--mode", default="paper")
    parser.add_argument(
        "--dedupe-apply",
        action="store_true",
        help="Remove exact duplicate trade rows after creating a timestamped backup.",
    )
    args = parser.parse_args()
    rep = audit(db_path=args.db, mode=args.mode, dedupe_apply=args.dedupe_apply)
    print(json.dumps(rep, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
