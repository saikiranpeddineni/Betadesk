"""Broker abstraction.

Add a broker by subclassing Broker and registering it in `make_broker`.
Fills flow to the engine through `drain_fills()` so position accounting and
trade records work identically for every implementation.
"""

from __future__ import annotations

import asyncio
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from app.core.domain import (
    AccountSnapshot,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    Position,
    utcnow,
)


class StopUpdateStatus(StrEnum):
    UPDATED = "updated"                # new stop confirmed live at broker
    ALREADY_BETTER = "already_better"  # existing stop is >= requested; still hedged
    REJECTED_GEOMETRY = "rejected_geometry"  # stop on wrong side of market; old stop (if any) untouched
    NO_POSITION = "no_position"
    FAILED = "failed"                  # transient/unknown failure; hedged flag says if a stop remains
    UNSUPPORTED = "unsupported"


@dataclass
class StopUpdateResult:
    """Typed outcome of a protective-stop update.

    Truthy iff the requested (or a better) stop is confirmed live, so legacy
    ``if await broker.update_stop_loss(...):`` callers keep working while new
    callers can distinguish "still hedged at old stop" (no emergency exit)
    from "naked" (emergency exit after retries).
    """

    ok: bool
    status: StopUpdateStatus
    symbol: str = ""
    stop_price: float | None = None
    hedged: bool = False
    attempts: int = 1
    detail: str = ""
    # True when a transient failure means we do not KNOW whether a stop is
    # live. Distinct from confirmed-unhedged (hedged=False, unknown=False).
    # For legacy consumers that emergency-exit on `not hedged`, hedged is
    # coerced True while unknown (assume hedged, retry/synthetic-guard);
    # new consumers must check hedged_unknown first.
    hedged_unknown: bool = False

    def __post_init__(self) -> None:
        if self.hedged_unknown and not self.ok:
            self.hedged = True

    def __bool__(self) -> bool:
        return self.ok

    @property
    def retryable(self) -> bool:
        return self.status == StopUpdateStatus.FAILED and not self.ok


def classify_rejection(reason: str | None) -> str:
    """Classify a broker rejection reason for cooldown/blacklist handling."""
    t = (reason or "").lower()
    if any(k in t for k in ("not shortable", "non-shortable", "not easy to borrow",
                            "easy_to_borrow", "hard to borrow", "shorting is not",
                            "cannot be sold short", "not marginable")):
        return "non_shortable"
    if any(k in t for k in ("insufficient qty", "qty available", "held_for_orders",
                            "held for orders", "shares held")):
        # Shares reserved by resting protective legs: not a buying-power
        # shortfall, must not trigger BP cooldowns/blacklists.
        return "insufficient_qty"
    if any(k in t for k in ("insufficient buying power", "buying power",
                            "insufficient funds", "40310000")):
        return "insufficient_buying_power"
    if any(k in t for k in ("stop_loss.stop_price", "42210000", "base_price")):
        return "stop_geometry"
    return "other"


def valid_price(x) -> bool:  # noqa: ANN001
    try:
        v = float(x)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0


class Fill(BaseModel):
    order_id: str
    symbol: str
    side: OrderSide
    qty: float
    price: float
    commission: float = 0.0
    # Alpaca snapshots carry cumulative order state separately from this fill delta.
    order_filled_qty: float | None = None
    order_filled_avg_price: float | None = None
    order_status: OrderStatus | None = None
    # Populated only for broker-linked orders missing from the local OMS.
    order_snapshot: Order | None = None
    strategy: str = "manual"
    reason: str = ""
    ts: datetime = Field(default_factory=utcnow)


class Broker(ABC):
    name: str = "abstract"
    is_paper: bool = True

    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def account(self) -> AccountSnapshot: ...

    @abstractmethod
    async def positions(self) -> list[Position]: ...

    @abstractmethod
    async def open_orders(self) -> list[Order]: ...

    @abstractmethod
    async def submit(self, req: OrderRequest, leg: str | None = None) -> Order: ...

    @abstractmethod
    async def cancel(self, order_id: str) -> bool: ...

    @abstractmethod
    async def close_position(self, symbol: str, reason: str = "manual", leg: str = "exit") -> Order | None: ...

    @abstractmethod
    async def flatten_all(self, reason: str = "flatten") -> list[Order]: ...

    @abstractmethod
    async def resize_protective_orders(self, symbol: str, new_qty: float) -> bool: ...

    # =============================================================================
    # [MODIFIED 2026-10-23]: Add get_session_closed_orders hook for offline reconciliation
    # ORIGINAL INTENT: Broker base class did not define order history query interface.
    # REASON FOR CHANGE: When the engine restarts or reconnects, it needs to query closed orders
    # executed during the trading day to reconcile fills that happened during process downtime.
    # SAFE ROLLBACK: Remove the get_session_closed_orders method below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def get_session_closed_orders(self, session_date, limit: int = 500) -> list:  # noqa: ANN001
        """Query closed orders filled during session_date. Default empty.

        Implementations raise on fetch failure / incomplete pagination so
        callers can distinguish "none" from "unknown"."""
        return []
    # =============================================================================

    async def update_stop_loss(self, symbol: str, stop_price: float) -> StopUpdateResult:
        """Ratchet an open position's stop to a better price (trailing).

        Only ever called with an improvement in the position's favor.
        Returns a typed StopUpdateResult (truthy on success).
        Default: unsupported.
        """
        return StopUpdateResult(False, StopUpdateStatus.UNSUPPORTED, symbol, stop_price,
                                hedged=False, detail="broker does not support stop updates")

    async def update_stop_loss_with_retry(
        self, symbol: str, stop_price: float, attempts: int = 3,
        backoff_sec: float = 0.25,
    ) -> StopUpdateResult:
        """Retry transient stop-update failures with backoff.

        Geometry/already-better/no-position outcomes are terminal (retrying
        the identical request cannot help); only FAILED is retried. Callers
        must emergency-exit only when the final result is not ok AND not
        hedged -- a failed ratchet that leaves the old stop live is not a
        naked position.
        """
        last: StopUpdateResult | None = None
        for attempt in range(1, max(1, attempts) + 1):
            try:
                res = await self.update_stop_loss(symbol, stop_price)
            except Exception as exc:  # noqa: BLE001 - converted to typed failure
                res = StopUpdateResult(False, StopUpdateStatus.FAILED, symbol,
                                       stop_price, hedged_unknown=True, detail=str(exc))
            if isinstance(res, bool):  # third-party/mock brokers
                res = StopUpdateResult(
                    res,
                    StopUpdateStatus.UPDATED if res else StopUpdateStatus.FAILED,
                    symbol, stop_price, hedged=res)
            res.attempts = attempt
            last = res
            if res.ok or not res.retryable:
                return res
            if attempt < attempts:
                await asyncio.sleep(backoff_sec * (2 ** (attempt - 1)))
        assert last is not None
        return last

    @abstractmethod
    def drain_fills(self) -> list[Fill]:
        """Return fills that occurred since the last drain (and clear them)."""

    async def cancel_all(self) -> int:
        n = 0
        for order in await self.open_orders():
            try:
                if await self.cancel(order.id):
                    n += 1
            except Exception:  # noqa: BLE001 - one bad cancel must not strand the rest
                continue
        return n

    async def close(self) -> None:  # pragma: no cover - default no-op
        return None


def make_broker(name: str, settings, db=None, mode: str | None = None) -> Broker:  # noqa: ANN001
    """Broker factory. Register new brokers here.

    Engine hook for paper-state persistence (exact):
        make_broker(broker_name, settings, db=self.db, mode=mode)
    Without db, the paper sim is ephemeral (backtests/demo unit use)."""
    if name == "paper_sim":
        from app.brokers.paper import PaperBroker

        allow_margin = getattr(settings, "paper_allow_margin",
                               getattr(settings, "allow_margin", True))
        return PaperBroker(
            starting_cash=settings.paper_starting_cash,
            slippage_bps=settings.paper_slippage_bps,
            commission_per_share=settings.paper_commission_per_share,
            allow_margin=bool(allow_margin),
            db=db if db is not None else getattr(settings, "db", None),
            mode=mode or getattr(settings, "mode", None),
        )
    if name == "alpaca":
        from app.brokers.alpaca import AlpacaBroker

        return AlpacaBroker(
            api_key=settings.alpaca_api_key,
            api_secret=settings.alpaca_api_secret,
            paper=settings.alpaca_paper,
        )
    raise ValueError(f"Unknown broker {name!r}")
