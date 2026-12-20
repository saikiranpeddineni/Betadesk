"""Local persistence (SQLite via SQLAlchemy 2.0).

Stores orders, closed trades, equity snapshots, backtest runs and app
settings (watchlist, risk config, strategy overrides). Everything stays on
this machine.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import String, Text, create_engine, event, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app.core.domain import Order, TradeRecord


class Base(DeclarativeBase):
    pass


def _utc_naive(ts: datetime) -> datetime:
    """Normalize to naive UTC for SQLite storage (naive input = UTC)."""
    if ts.tzinfo is None:
        return ts
    return ts.astimezone(UTC).replace(tzinfo=None)


def _utc_aware(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def _assert_json_types(value, path: str = "value") -> None:  # noqa: ANN001
    """Reject values json would silently coerce (datetime/set/tuple/...)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return
    if isinstance(value, list):
        for i, v in enumerate(value):
            _assert_json_types(v, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"set_setting {path}: dict keys must be str, got {type(k).__name__}")
            _assert_json_types(v, f"{path}.{k}")
        return
    raise TypeError(
        f"set_setting {path}: {type(value).__name__} is not JSON-type-preserving; "
        "convert explicitly (e.g. isoformat/list) before storing")


def _loads_dict(payload) -> dict | None:  # noqa: ANN001
    try:
        data = json.loads(payload)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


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
        # Index migration for pre-existing DBs (create_all never alters).
        with self.engine.begin() as conn:
            for stmt in (
                "CREATE INDEX IF NOT EXISTS ix_orders_ts ON orders (ts)",
                "CREATE INDEX IF NOT EXISTS ix_orders_mode ON orders (mode)",
                "CREATE INDEX IF NOT EXISTS ix_trades_exit_at ON trades (exit_at)",
                "CREATE INDEX IF NOT EXISTS ix_trades_symbol ON trades (symbol)",
                "CREATE INDEX IF NOT EXISTS ix_trades_mode ON trades (mode)",
                "CREATE INDEX IF NOT EXISTS ix_equity_snapshots_ts ON equity_snapshots (ts)",
                "CREATE INDEX IF NOT EXISTS ix_equity_snapshots_mode ON equity_snapshots (mode)",
                "CREATE INDEX IF NOT EXISTS ix_backtest_runs_created_at ON backtest_runs (created_at)",
            ):
                try:
                    conn.execute(text(stmt))
                except Exception:  # noqa: BLE001 - legacy schema variant; non-fatal
                    pass
# =============================================================================

    def _session(self) -> Session:
        return Session(self.engine)

    # ---- orders / trades / equity ----

    def save_order(self, order: Order, mode: str) -> None:
        with self._session() as s:
            row = s.get(OrderRow, order.id)
            payload = order.model_dump_json()
            if row is None:
                s.add(OrderRow(id=order.id, ts=_utc_naive(order.submitted_at), mode=mode, payload=payload))
            else:
                row.payload = payload
                row.mode = mode
                row.ts = _utc_naive(order.submitted_at)
            s.commit()

    def get_order_by_id(self, order_id: str, mode: str) -> Order | None:
        """Return an exact order owned by the requested engine mode."""
        with self._session() as s:
            row = s.get(OrderRow, order_id)
            if row is None or row.mode != mode:
                return None
            try:
                return Order.model_validate_json(row.payload)
            except Exception:  # noqa: BLE001 - corrupt row must not crash restore
                return None

    def get_last_strategy(self, symbol: str, mode: str) -> str:
        with self._session() as s:
            stmt = select(OrderRow).where(OrderRow.mode == mode).order_by(OrderRow.ts.desc()).limit(100)
            for row in s.scalars(stmt):
                payload = _loads_dict(row.payload)
                if payload and payload.get("symbol") == symbol:
                    return payload.get("strategy", "alpaca")
        return "alpaca"

    # =============================================================================
    # [MODIFIED 2026-12-19]: Idempotent Trade Persistence & Stuck-Order Lookup
    # ORIGINAL INTENT: save_trade() merged solely by random UUID trade.id, allowing
    # identical duplicate executions (24 duplicate rows on 2026-11-06, +$377.36 overstated)
    # to be inserted when live fill recording and offline reconciliation overlapped.
    # No query helper existed to locate orders stuck in 'submitted' status.
    # REASON FOR CHANGE: Prevent future duplicate trade rows while preserving distinct
    # partial fills (different exit_at/qty/price), and enable periodic broker sync of
    # stuck 'submitted' orders (144 historical paper rows including SNOW Dec 16).
    # SAFE ROLLBACK: Restore previous save_trade() preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def save_trade(self, trade: TradeRecord, mode: str) -> None:
    #     with self._session() as s:
    #         s.merge(
    #             TradeRow(
    #                 id=trade.id,
    #                 exit_at=_utc_naive(trade.exit_at),
    #                 symbol=trade.symbol,
    #                 pnl=trade.pnl,
    #                 mode=mode,
    #                 payload=trade.model_dump_json(),
    #             )
    #         )
    #         s.commit()
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def get_orders_by_status(self, statuses: tuple[str, ...] | list[str], mode: str, limit: int = 500) -> list[Order]:
        """Return orders in `mode` whose JSON status matches any value in `statuses`."""
        wanted = {str(st).lower() for st in statuses}
        out: list[Order] = []
        with self._session() as s:
            stmt = select(OrderRow).where(OrderRow.mode == mode).order_by(OrderRow.ts.desc()).limit(limit)
            for row in s.scalars(stmt):
                try:
                    ord_obj = Order.model_validate_json(row.payload)
                except Exception:  # noqa: BLE001 - corrupt row must not halt sync
                    continue
                st_val = ord_obj.status.value if hasattr(ord_obj.status, "value") else str(ord_obj.status)
                if st_val.lower() in wanted:
                    out.append(ord_obj)
        return out

    def save_trade(self, trade: TradeRecord, mode: str) -> None:
        exit_naive = _utc_naive(trade.exit_at)
        with self._session() as s:
            existing = s.get(TradeRow, trade.id)
            if existing is None:
                # Duplicate-execution guard: reject exact twin with a different UUID.
                cands = s.scalars(
                    select(TradeRow).where(
                        TradeRow.mode == mode,
                        TradeRow.symbol == trade.symbol,
                        TradeRow.exit_at == exit_naive,
                        TradeRow.pnl == trade.pnl,
                    )
                ).all()
                for row in cands:
                    prev = _loads_dict(row.payload) or {}
                    if (
                        str(prev.get("side", "")) == str(trade.side)
                        and str(prev.get("strategy", "")) == str(trade.strategy)
                        and round(float(prev.get("qty", 0.0) or 0.0), 6) == round(float(trade.qty), 6)
                        and round(float(prev.get("entry_price", 0.0) or 0.0), 4) == round(float(trade.entry_price), 4)
                        and round(float(prev.get("exit_price", 0.0) or 0.0), 4) == round(float(trade.exit_price), 4)
                    ):
                        return
            s.merge(
                TradeRow(
                    id=trade.id,
                    exit_at=exit_naive,
                    symbol=trade.symbol,
                    pnl=trade.pnl,
                    mode=mode,
                    payload=trade.model_dump_json(),
                )
            )
            s.commit()
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-12-19]: Add get_booked_trade_qty_for_order Helper
    # ORIGINAL INTENT: Database provided save_trade() dedupe and get_orders_by_status(),
    # but no helper to check how many shares of a broker order_id were already booked
    # in persisted TradeRecord rows (entry or exit).
    # REASON FOR CHANGE: Dec 14-16 forensic audit proved 34/34 real qty>0 entries in
    # paper:quarantined_fills were already booked in trades.exit_order_id (AAOI 4e9d949b,
    # NET d1e4ad85, CRWV 6550c394). Comparing booked qty vs fill/cumulative qty prevents
    # false-alarm quarantine entries and spurious reconciliation storms while still
    # catching genuine foreign fills and unbooked partial-fill residuals.
    # SAFE ROLLBACK: Remove get_booked_trade_qty_for_order() below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def get_booked_trade_qty_for_order(self, order_id: str, mode: str, limit: int = 1000) -> float:
        """Return total trade qty already persisted for `order_id` in `mode`."""
        oid = str(order_id or "").strip()
        if not oid:
            return 0.0
        total = 0.0
        with self._session() as s:
            stmt = (
                select(TradeRow)
                .where(TradeRow.mode == mode)
                .order_by(TradeRow.exit_at.desc())
                .limit(limit)
            )
            for row in s.scalars(stmt):
                prev = _loads_dict(row.payload)
                if not prev:
                    continue
                if str(prev.get("exit_order_id") or "") == oid or str(prev.get("entry_order_id") or "") == oid:
                    try:
                        total += float(prev.get("qty", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        pass
        return total
    # =============================================================================

    def recent_trades(self, mode: str | None = None, limit: int = 200) -> list[dict]:
        with self._session() as s:
            stmt = select(TradeRow).order_by(TradeRow.exit_at.desc()).limit(limit)
            if mode:
                stmt = stmt.where(TradeRow.mode == mode)
            return [d for r in s.scalars(stmt) if (d := _loads_dict(r.payload)) is not None]

    def recent_orders(self, mode: str | None = None, limit: int = 200) -> list[dict]:
        with self._session() as s:
            stmt = select(OrderRow).order_by(OrderRow.ts.desc()).limit(limit)
            if mode:
                stmt = stmt.where(OrderRow.mode == mode)
            return [d for r in s.scalars(stmt) if (d := _loads_dict(r.payload)) is not None]

    def save_equity(self, equity: float, cash: float, mode: str, ts: datetime | None = None) -> None:
        with self._session() as s:
            s.add(EquityRow(ts=_utc_naive(ts or datetime.now(UTC)), mode=mode, equity=equity, cash=cash))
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
        return [(_utc_aware(r.ts), r.equity) for r in reversed(rows)]

    # ---- backtests ----

    def save_backtest(self, run_id: str, created_at: datetime, summary: dict, payload: dict) -> None:
        with self._session() as s:
            s.merge(
                BacktestRow(
                    id=run_id,
                    created_at=_utc_naive(created_at),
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
                summary_dict = _loads_dict(r.summary) or {}

                # Guarantee symbols is always a list of strings
                symbols = summary_dict.get("symbols")
                if not symbols:
                    try:
                        p = _loads_dict(r.payload) or {}
                        params = p.get("params", {}) if isinstance(p.get("params", {}), dict) else {}
                        raw_syms = params.get("symbols") or p.get("symbols") or []
                        symbols = list(raw_syms) if isinstance(raw_syms, (list, tuple, set)) else []
                        if not summary_dict.get("days"):
                            summary_dict["days"] = params.get("days") or p.get("days")
                    except Exception:
                        symbols = []

                if not isinstance(symbols, list):
                    symbols = [str(symbols)] if symbols else []

                summary_dict["symbols"] = symbols
                # Row identity wins over any id/created_at inside summary.
                out.append({**summary_dict, "id": r.id,
                            "created_at": _utc_aware(r.created_at).isoformat()})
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
        """Read a setting. Mode-scoped keys fall back to the legacy bare key;
        a corrupt scoped value also falls back to legacy, then default."""
        with self._session() as s:
            if mode:
                row = s.get(SettingRow, f"{mode}:{key}")
                if row:
                    try:
                        return json.loads(row.value)
                    except Exception:  # noqa: BLE001 - fall through to legacy
                        pass
            row = s.get(SettingRow, key)
            if row:
                try:
                    return json.loads(row.value)
                except Exception:  # noqa: BLE001
                    return default
            return default

    def set_setting(self, key: str, value, mode: str | None = None) -> None:  # noqa: ANN001
        _assert_json_types(value)
        with self._session() as s:
            k = f"{mode}:{key}" if mode else key
            s.merge(SettingRow(key=k, value=json.dumps(value)))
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
        cutoff = _utc_naive(datetime.now(UTC) - timedelta(days=retention_days))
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
