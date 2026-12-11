"""Structured application logging.

Log records go to three places: stdlib logging (console), an in-memory ring
buffer served over the REST API, and any subscribed sinks (the WebSocket hub
subscribes so the UI log panel streams in real time).
"""

from __future__ import annotations

import logging
import pathlib
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from threading import Lock

from pydantic import BaseModel

_std = logging.getLogger("alphadesk")


class LogEntry(BaseModel):
    ts: datetime
    level: str
    source: str
    message: str


class AppLog:
    """Ring-buffered app log with pluggable broadcast sinks."""

    def __init__(self, capacity: int = 1000) -> None:
        self._buffer: deque[LogEntry] = deque(maxlen=capacity)
        self._sinks: list[Callable[[LogEntry], None]] = []
        self._lock = Lock()

    def subscribe(self, sink: Callable[[LogEntry], None]) -> None:
        with self._lock:
            if sink not in self._sinks:
                self._sinks.append(sink)

    def log(self, level: str, source: str, message: str) -> LogEntry:
        entry = LogEntry(ts=datetime.now(UTC), level=level, source=source, message=message)
        with self._lock:
            self._buffer.append(entry)
        getattr(_std, level if level != "trade" else "info")(f"[{source}] {message}")
        for sink in list(self._sinks):
            try:
                sink(entry)
            except Exception:  # noqa: BLE001 - a broken sink must never kill the engine
                pass
        return entry

    def debug(self, source: str, message: str) -> LogEntry:
        return self.log("debug", source, message)

    def info(self, source: str, message: str) -> LogEntry:
        return self.log("info", source, message)

    def warning(self, source: str, message: str) -> LogEntry:
        return self.log("warning", source, message)

    def error(self, source: str, message: str) -> LogEntry:
        return self.log("error", source, message)

    def trade(self, source: str, message: str) -> LogEntry:
        """Trade-level events, highlighted in the UI."""
        return self.log("trade", source, message)

    def recent(self, limit: int = 200) -> list[LogEntry]:
        # limit<=0 means "none", not items[-0:] == everything.
        if limit is None or int(limit) <= 0:
            return []
        with self._lock:
            items = list(self._buffer)
        return items[-int(limit):]


def configure_std_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Persist to file -- the in-memory ring buffer dies on restart, which made
    # post-mortems (e.g. 2026-08-24) depend on reconstruction from trades.
    try:
        from logging.handlers import RotatingFileHandler

        # Never pollute production log files when executing unit test suites
        import os
        import sys

        if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
            return

        from app.config import DATA_DIR

        log_dir = DATA_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = (log_dir / "alphadesk.log").resolve()
        # configure_std_logging may run on every engine (re)start: never
        # stack duplicate file handlers (each line written N times).
        for handler in _std.handlers:
            if isinstance(handler, logging.handlers.RotatingFileHandler) and \
                    pathlib.Path(handler.baseFilename).resolve() == log_path:
                break
        else:
            fh = logging.handlers.RotatingFileHandler(
                log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
            )
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
            _std.addHandler(fh)
    except Exception:  # noqa: BLE001 - logging must never crash the app
        pass
    # Quiet noisy third-party loggers
    for noisy in ("httpx", "urllib3", "yfinance", "peewee", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


applog = AppLog()
