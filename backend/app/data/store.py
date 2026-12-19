"""SQLite OHLCV bar cache.

Persists fetched bars so restarts and repeat backtests don't re-download
history. Plain sqlite3 keyed on (provider, symbol, timeframe, ts) -- small,
fast, zero-config. Bars from different providers never blend: switching
providers re-populates fresh rows instead of overwriting.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

import pandas as pd

from app.data.base import BAR_COLUMNS, empty_bars, normalize_bars


class BarCache:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._lock = Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            cols = [r[1] for r in self._conn.execute("PRAGMA table_info(bars)").fetchall()]
            if cols and "provider" not in cols:
                # Legacy schema without provenance: drop it rather than risk
                # blending bars from different data sources.
                self._conn.execute("DROP TABLE bars")
                self._conn.commit()
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bars (
                    provider TEXT NOT NULL,
                    symbol   TEXT NOT NULL,
                    tf       TEXT NOT NULL,
                    ts       INTEGER NOT NULL,
                    open     REAL, high REAL, low REAL, close REAL, volume REAL,
                    PRIMARY KEY (provider, symbol, tf, ts)
                )
                """
            )
            self._conn.commit()

    def upsert(self, symbol: str, timeframe: str, df: pd.DataFrame, provider: str = "default") -> int:
        if df.empty:
            return 0

        def _ts_sec(ts) -> int:
            # Naive timestamps are UTC by convention in this cache.
            if getattr(ts, "tzinfo", None) is None:
                ts = ts.replace(tzinfo=UTC)
            sec = int(ts.timestamp())
            if sec > 10**11:  # ponytail: guard against ms-epoch rows sneaking in
                sec //= 1000
            return sec

        rows = [
            (
                provider.lower(),
                symbol.upper(),
                timeframe,
                _ts_sec(ts),
                float(r["open"]), float(r["high"]), float(r["low"]),
                float(r["close"]), float(r["volume"]),
            )
            for ts, r in df.iterrows()
        ]
        with self._lock:
            self._conn.executemany(
                "INSERT OR REPLACE INTO bars (provider, symbol, tf, ts, open, high, low, close, volume) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            self._conn.commit()
        return len(rows)

    def query(
        self,
        symbol: str,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
        provider: str = "default",
    ) -> pd.DataFrame:
        # =============================================================================
        # [MODIFIED 2026-12-19]: Filter Out Legacy Corrupt ms-Epoch Rows on Read
        # ORIGINAL INTENT: query() and coverage() assumed all rows had epoch-second ts.
        # REASON FOR CHANGE: 17,137 legacy ms-epoch duplicate rows (ts > 10**11) existed
        # in bars_cache.db, causing year-58621 crashes when queried without bounds.
        # SAFE ROLLBACK: Remove AND ts < 100000000000 below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # sql = "SELECT ts, open, high, low, close, volume FROM bars WHERE provider=? AND symbol=? AND tf=?"
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        sql = "SELECT ts, open, high, low, close, volume FROM bars WHERE provider=? AND symbol=? AND tf=? AND ts < 100000000000"
        # =============================================================================
        params: list[object] = [provider.lower(), symbol.upper(), timeframe]
        if start is not None:
            sql += " AND ts >= ?"
            params.append(int((start if start.tzinfo else start.replace(tzinfo=UTC)).timestamp()))
        if end is not None:
            sql += " AND ts < ?"
            params.append(int((end if end.tzinfo else end.replace(tzinfo=UTC)).timestamp()))
        sql += " ORDER BY ts"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        if not rows:
            return empty_bars()
        df = pd.DataFrame(rows, columns=["ts", *BAR_COLUMNS])
        df["ts"] = pd.to_datetime(df["ts"], unit="s", utc=True)
        df = df.set_index("ts")
        return normalize_bars(df)  # drop corrupt/invalid cached rows

    def coverage(self, symbol: str, timeframe: str, provider: str = "default") -> tuple[datetime, datetime] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(ts), MAX(ts) FROM bars WHERE provider=? AND symbol=? AND tf=? AND ts < 100000000000",
                (provider.lower(), symbol.upper(), timeframe),
            ).fetchone()
        if not row or row[0] is None:
            return None
        return (
            datetime.fromtimestamp(row[0], tz=UTC),
            datetime.fromtimestamp(row[1], tz=UTC),
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
