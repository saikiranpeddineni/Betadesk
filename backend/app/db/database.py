"""Local persistence (SQLite via SQLAlchemy 2.0).

Stores orders, closed trades, equity snapshots, backtest runs and app
settings (watchlist, risk config, strategy overrides). Everything stays on
this machine.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import String, Text, create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app.core.domain import Order, TradeRecord


class Base(DeclarativeBase):
    pass


# =============================================================================
# [MODIFIED 2026-10-14]: Add Indexing to Core DB Rows (P2-24)
# ORIGINAL INTENT: ts, mode, exit_at, and symbol lacked indices, leading to full-table scans.
# REASON FOR CHANGE: Index query-critical fields to optimize dashboard, telemetry, and order lookups.
# SAFE ROLLBACK: Previous unindexed mappings preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# class OrderRow(Base):
#     __tablename__ = "orders"
#     id: Mapped[str] = mapped_column(String(40), primary_key=True)
#     ts: Mapped[datetime]
#     mode: Mapped[str] = mapped_column(String(10))
#     payload: Mapped[str] = mapped_column(Text)
#
#
# class TradeRow(Base):
#     __tablename__ = "trades"
#     id: Mapped[str] = mapped_column(String(40), primary_key=True)
#     exit_at: Mapped[datetime]
#     symbol: Mapped[str] = mapped_column(String(12))
#     pnl: Mapped[float]
#     mode: Mapped[str] = mapped_column(String(10))
#     payload: Mapped[str] = mapped_column(Text)
#
#
# class EquityRow(Base):
#     __tablename__ = "equity_snapshots"
#     id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
#     ts: Mapped[datetime]
#     mode: Mapped[str] = mapped_column(String(10))
#     equity: Mapped[float]
#     cash: Mapped[float]
# -----------------------------------------------------------------------------
# [NEW CODE]:
class OrderRow(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    ts: Mapped[datetime] = mapped_column(index=True)
    mode: Mapped[str] = mapped_column(String(10), index=True)
    payload: Mapped[str] = mapped_column(Text)


class TradeRow(Base):
    __tablename__ = "trades"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    exit_at: Mapped[datetime] = mapped_column(index=True)
    symbol: Mapped[str] = mapped_column(String(12), index=True)
    pnl: Mapped[float]
    mode: Mapped[str] = mapped_column(String(10), index=True)
    payload: Mapped[str] = mapped_column(Text)


class EquityRow(Base):
    __tablename__ = "equity_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(index=True)
    mode: Mapped[str] = mapped_column(String(10), index=True)
    equity: Mapped[float]
    cash: Mapped[float]
# =============================================================================


class BacktestRow(Base):
    __tablename__ = "backtest_runs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    created_at: Mapped[datetime]
    summary: Mapped[str] = mapped_column(Text)  # params + metrics (list view)
    payload: Mapped[str] = mapped_column(Text)  # full result


class SettingRow(Base):
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


# =============================================================================
# [MODIFIED 2026-11-11]: Enable SQLite WAL (Write-Ahead Logging) Mode & Busy Timeout
# ORIGINAL INTENT: SQLite engine was created without PRAGMA journal_mode=WAL, using default
# rollback journal mode which locks the entire database file during writes and causes
# concurrency bottlenecks during high-frequency telemetry / order writes.
# REASON FOR CHANGE: WAL mode allows concurrent readers while a write is occurring, and
# busy_timeout=5000 gives transactions 5 seconds to acquire locks instead of immediately failing
# with sqlite3.OperationalError: database is locked.
# SAFE ROLLBACK: Original create_engine preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# class Database:
#     def __init__(self, path: Path) -> None:
#         path.parent.mkdir(parents=True, exist_ok=True)
#         self.engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
#         Base.metadata.create_all(self.engine)
# -----------------------------------------------------------------------------
# [NEW CODE]:
class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})

        @event.listens_for(self.engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, connection_record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

        Base.metadata.create_all(self.engine)
# =============================================================================

    def _session(self) -> Session:
        return Session(self.engine)

    # ---- orders / trades / equity ----

    def save_order(self, order: Order, mode: str) -> None:
        with self._session() as s:
            row = s.get(OrderRow, order.id)
            payload = order.model_dump_json()
            if row is None:
                s.add(OrderRow(id=order.id, ts=order.submitted_at, mode=mode, payload=payload))
            else:
                row.payload = payload
            s.commit()

    def get_order_by_id(self, order_id: str, mode: str) -> Order | None:
        """Return an exact order owned by the requested engine mode."""
        with self._session() as s:
            row = s.get(OrderRow, order_id)
            if row is None or row.mode != mode:
                return None
            return Order.model_validate_json(row.payload)

    def get_last_strategy(self, symbol: str, mode: str) -> str:
        with self._session() as s:
            stmt = select(OrderRow).where(OrderRow.mode == mode).order_by(OrderRow.ts.desc()).limit(100)
            for row in s.scalars(stmt):
                try:
                    payload = json.loads(row.payload)
                    if payload.get("symbol") == symbol:
                        return payload.get("strategy", "alpaca")
                except Exception:
                    continue
        return "alpaca"

    def save_trade(self, trade: TradeRecord, mode: str) -> None:
        with self._session() as s:
            s.merge(
                TradeRow(
                    id=trade.id,
                    exit_at=trade.exit_at,
                    symbol=trade.symbol,
                    pnl=trade.pnl,
                    mode=mode,
                    payload=trade.model_dump_json(),
                )
            )
            s.commit()

    def recent_trades(self, mode: str | None = None, limit: int = 200) -> list[dict]:
        with self._session() as s:
            stmt = select(TradeRow).order_by(TradeRow.exit_at.desc()).limit(limit)
            if mode:
                stmt = stmt.where(TradeRow.mode == mode)
            return [json.loads(r.payload) for r in s.scalars(stmt)]

    def recent_orders(self, mode: str | None = None, limit: int = 200) -> list[dict]:
        with self._session() as s:
            stmt = select(OrderRow).order_by(OrderRow.ts.desc()).limit(limit)
            if mode:
                stmt = stmt.where(OrderRow.mode == mode)
            return [json.loads(r.payload) for r in s.scalars(stmt)]

    def save_equity(self, equity: float, cash: float, mode: str, ts: datetime | None = None) -> None:
        with self._session() as s:
            s.add(EquityRow(ts=ts or datetime.now(UTC), mode=mode, equity=equity, cash=cash))
            s.commit()

    def equity_history(self, mode: str, limit: int = 2000) -> list[tuple[datetime, float]]:
        with self._session() as s:
            stmt = (
                select(EquityRow)
                .where(EquityRow.mode == mode)
                .order_by(EquityRow.ts.desc())
                .limit(limit)
            )
            rows = list(s.scalars(stmt))
        return [(r.ts.replace(tzinfo=UTC), r.equity) for r in reversed(rows)]

    # ---- backtests ----

    def save_backtest(self, run_id: str, created_at: datetime, summary: dict, payload: dict) -> None:
        with self._session() as s:
            s.merge(
                BacktestRow(
                    id=run_id,
                    created_at=created_at,
                    summary=json.dumps(summary, default=str),
                    payload=json.dumps(payload, default=str),
                )
            )
            s.commit()

    # =============================================================================
    # [MODIFIED 2026-11-12]: Safe Backtest History Retrieval with Payload Fallbacks
    # ORIGINAL INTENT: Unconditionally unpacked json.loads(r.summary).
    # REASON FOR CHANGE: If summary lacked symbols or days (or contained malformed JSON),
    # frontend crashed with TypeError: Cannot read properties of undefined (reading 'join'),
    # causing backtest history modal to black out and unmount.
    # SAFE ROLLBACK: Previous list_backtests implementation preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def list_backtests(self, limit: int = 50) -> list[dict]:
    #     with self._session() as s:
    #         stmt = select(BacktestRow).order_by(BacktestRow.created_at.desc()).limit(limit)
    #         return [
    #             {"id": r.id, "created_at": r.created_at.isoformat(), **json.loads(r.summary)}
    #             for r in s.scalars(stmt)
    #         ]
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def list_backtests(self, limit: int = 50) -> list[dict]:
        with self._session() as s:
            stmt = select(BacktestRow).order_by(BacktestRow.created_at.desc()).limit(limit)
            out: list[dict] = []
            for r in s.scalars(stmt):
                try:
                    summary_dict = json.loads(r.summary) if r.summary else {}
                except Exception:
                    summary_dict = {}

                # Guarantee symbols is always a list of strings
                symbols = summary_dict.get("symbols")
                if not symbols:
                    try:
                        p = json.loads(r.payload) if r.payload else {}
                        params = p.get("params", {})
                        raw_syms = params.get("symbols") or p.get("symbols") or []
                        symbols = list(raw_syms) if isinstance(raw_syms, (list, tuple, set)) else []
                        if not summary_dict.get("days"):
                            summary_dict["days"] = params.get("days") or p.get("days")
                    except Exception:
                        symbols = []

                if not isinstance(symbols, list):
                    symbols = [str(symbols)] if symbols else []

                summary_dict["symbols"] = symbols
                out.append({"id": r.id, "created_at": r.created_at.isoformat(), **summary_dict})
            return out
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-11-12]: Safe Backtest Run Retrieval with Structural Field Defaults
    # ORIGINAL INTENT: Unconditionally returned json.loads(row.payload).
    # REASON FOR CHANGE: Historical or script-generated runs in backtest_runs may omit
    # equity_curve, warnings, trades, or metrics, triggering frontend TypeError and UI blackout on View click.
    # SAFE ROLLBACK: Previous get_backtest implementation preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def get_backtest(self, run_id: str) -> dict | None:
    #     with self._session() as s:
    #         row = s.get(BacktestRow, run_id)
    #         return json.loads(row.payload) if row else None
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def get_backtest(self, run_id: str) -> dict | None:
        with self._session() as s:
            row = s.get(BacktestRow, run_id)
            if not row or not row.payload:
                return None
            try:
                data = json.loads(row.payload)
            except Exception:
                return None
            if not isinstance(data, dict):
                return None
            # Structural guarantees for frontend BacktestResult schema
            if "equity_curve" not in data or data["equity_curve"] is None:
                data["equity_curve"] = []
            if "warnings" not in data or data["warnings"] is None:
                data["warnings"] = []
            if "trades" not in data or data["trades"] is None:
                data["trades"] = []
            if "metrics" not in data or data["metrics"] is None:
                data["metrics"] = {}
            return data
    # =============================================================================

    # ---- settings ----

    def get_setting(self, key: str, default=None, mode: str | None = None):  # noqa: ANN001, ANN201
        """Read a setting. Mode-scoped keys fall back to the legacy bare key."""
        with self._session() as s:
            if mode:
                row = s.get(SettingRow, f"{mode}:{key}")
                if row:
                    # =============================================================================
                    # [MODIFIED 2026-10-14]: Safeguard Against Corrupt Setting JSON (Audit Finding 2.3)
                    # ORIGINAL INTENT: Direct json.loads call on row.value.
                    # REASON FOR CHANGE: Corrupt or truncated JSON in app_settings table crashed engine.start().
                    # SAFE ROLLBACK: Original return preserved below as comment.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # return json.loads(row.value)
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    try:
                        return json.loads(row.value)
                    except Exception:
                        return default
                    # =============================================================================
            row = s.get(SettingRow, key)
            if row:
                # =============================================================================
                # [MODIFIED 2026-10-14]: Safeguard Against Corrupt Setting JSON (Audit Finding 2.3)
                # ORIGINAL INTENT: Direct json.loads call on row.value.
                # REASON FOR CHANGE: Corrupt or truncated JSON in app_settings table crashed engine.start().
                # SAFE ROLLBACK: Original return preserved below as comment.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # return json.loads(row.value) if row else default
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                try:
                    return json.loads(row.value)
                except Exception:
                    return default
                # =============================================================================
            return default

    def set_setting(self, key: str, value, mode: str | None = None) -> None:  # noqa: ANN001
        with self._session() as s:
            k = f"{mode}:{key}" if mode else key
            s.merge(SettingRow(key=k, value=json.dumps(value, default=str)))
            s.commit()

    # =============================================================================
    # [MODIFIED 2026-10-14]: DB Retention Purge & VACUUM (P2-24)
    # ORIGINAL INTENT: Database grew unbounded with zero purge, retention, or VACUUM.
    # REASON FOR CHANGE: Enforce P2-24: periodically prune old orders and equity snapshots
    # older than retention_days (default 30) and reclaim disk pages via VACUUM.
    # SAFE ROLLBACK: Remove purge_old_data or avoid calling it.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def purge_old_data(self, retention_days: int = 30) -> dict[str, int]:
        """Purge orders and equity snapshots older than retention_days, then VACUUM."""
        from datetime import timedelta

        from sqlalchemy import delete, text
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        purged = {"orders": 0, "equity_snapshots": 0}
        with self._session() as s:
            res_orders = s.execute(delete(OrderRow).where(OrderRow.ts < cutoff))
            purged["orders"] = res_orders.rowcount or 0
            res_equity = s.execute(delete(EquityRow).where(EquityRow.ts < cutoff))
            purged["equity_snapshots"] = res_equity.rowcount or 0
            s.commit()

        # VACUUM requires autocommit connection in SQLite
        try:
            with self.engine.connect() as conn:
                conn.execution_options(isolation_level="AUTOCOMMIT").execute(text("VACUUM"))
        except Exception:  # noqa: BLE001
            pass
        return purged
    # =============================================================================

    def close(self) -> None:
        self.engine.dispose()
