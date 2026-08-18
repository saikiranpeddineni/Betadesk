"""Alpaca broker adapter (alpaca-py SDK).

Maps the platform's order model onto Alpaca's REST API. Entries with a stop
and target become native bracket orders so protective exits live server-side
at the broker even if this machine goes offline. Fills are detected by
polling order state each engine tick and surfaced through drain_fills().
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.brokers.base import Broker, Fill
from app.core.domain import (
    AccountSnapshot,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
)
from app.core.logging import applog

_STATUS_MAP = {
    "new": OrderStatus.SUBMITTED,
    "accepted": OrderStatus.SUBMITTED,
    "pending_new": OrderStatus.SUBMITTED,
    "partially_filled": OrderStatus.SUBMITTED,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "expired": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
}


class AlpacaBroker(Broker):
    name = "alpaca"

    def __init__(self, api_key: str, api_secret: str, paper: bool = True) -> None:
        if not (api_key and api_secret):
            raise RuntimeError("Alpaca broker requires ALPACA_API_KEY and ALPACA_API_SECRET")
        try:
            from alpaca.trading.client import TradingClient
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("alpaca-py is not installed; run the install script") from exc
        self.is_paper = paper
        self._client = TradingClient(api_key, api_secret, paper=paper)
        self._fills: list[Fill] = []
        self._emitted_fill_ids: set[str] = set()
        self._meta: dict[str, tuple[str, str]] = {}  # order id -> (strategy, reason)

    async def connect(self) -> None:
        acct = await asyncio.to_thread(self._client.get_account)
        applog.info(
            "broker.alpaca",
            f"Connected to Alpaca ({'paper' if self.is_paper else 'LIVE'}) -- equity ${float(acct.equity):,.2f}",
        )
        
        # Silent poll to prevent duplication of pre-existing trades on restart
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus
        after = datetime.now(UTC) - timedelta(hours=24)
        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, limit=500),
            )
            for o in raw:
                self._emitted_fill_ids.add(str(o.id))
        except Exception as exc:  # noqa: BLE001
            applog.warning("broker.alpaca", f"Initial silent poll failed: {exc}")

    async def account(self) -> AccountSnapshot:
        acct = await asyncio.to_thread(self._client.get_account)
        return AccountSnapshot(
            equity=float(acct.equity),
            cash=float(acct.cash),
            buying_power=float(acct.buying_power),
        )

    async def positions(self) -> list[Position]:
        raw = await asyncio.to_thread(self._client.get_all_positions)
        out = []
        for p in raw:
            qty = float(p.qty)
            if str(p.side) == "PositionSide.SHORT" or qty < 0:
                qty = -abs(qty)
            out.append(
                Position(
                    symbol=p.symbol,
                    qty=qty,
                    avg_entry_price=float(p.avg_entry_price),
                    market_price=float(p.current_price or p.avg_entry_price),
                    strategy="alpaca",
                )
            )
        return out

    async def open_orders(self) -> list[Order]:
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus

        raw = await asyncio.to_thread(
            self._client.get_orders, GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=200)
        )
        return [self._to_order(o) for o in raw]

    def _to_order(self, o) -> Order:  # noqa: ANN001
        strategy, reason = self._meta.get(str(o.id), ("alpaca", ""))
        return Order(
            id=str(o.id),
            client_order_id=str(o.client_order_id or ""),
            symbol=o.symbol,
            side=OrderSide.BUY if str(o.side).endswith("BUY") or str(o.side) == "buy" else OrderSide.SELL,
            qty=float(o.qty or 0),
            order_type=OrderType.LIMIT if str(o.type).endswith("limit") else OrderType.MARKET,
            limit_price=float(o.limit_price) if o.limit_price else None,
            status=_STATUS_MAP.get(str(o.status).split(".")[-1].lower(), OrderStatus.SUBMITTED),
            filled_qty=float(o.filled_qty or 0),
            filled_avg_price=float(o.filled_avg_price) if o.filled_avg_price else None,
            strategy=strategy,
            reason=reason,
            submitted_at=o.submitted_at or datetime.now(UTC),
            filled_at=o.filled_at,
        )

    async def submit(self, req: OrderRequest) -> Order:
        from alpaca.trading.enums import OrderSide as ASide
        from alpaca.trading.enums import TimeInForce
        from alpaca.trading.requests import (
            LimitOrderRequest,
            MarketOrderRequest,
            StopLossRequest,
            TakeProfitRequest,
        )

        side = ASide.BUY if req.side == OrderSide.BUY else ASide.SELL
        qty = max(1, int(req.qty))  # brackets require whole shares
        kwargs: dict = {
            "symbol": req.symbol.upper(),
            "qty": qty,
            "side": side,
            "time_in_force": TimeInForce.DAY,
            "client_order_id": req.client_order_id,
        }
        if req.stop_loss is not None or req.take_profit is not None:
            from alpaca.trading.enums import OrderClass

            if req.stop_loss is not None and req.take_profit is not None:
                kwargs["order_class"] = OrderClass.BRACKET
            else:
                kwargs["order_class"] = OrderClass.OTO

            if req.stop_loss is not None:
                kwargs["stop_loss"] = StopLossRequest(stop_price=round(req.stop_loss, 2))
            if req.take_profit is not None:
                kwargs["take_profit"] = TakeProfitRequest(limit_price=round(req.take_profit, 2))

        if req.order_type == OrderType.LIMIT:
            request = LimitOrderRequest(limit_price=round(req.limit_price, 2), **kwargs)
        else:
            request = MarketOrderRequest(**kwargs)

        try:
            raw = await asyncio.to_thread(self._client.submit_order, request)
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.alpaca", f"Order rejected {req.symbol} {req.side} {qty}: {exc}")
            return Order(
                client_order_id=req.client_order_id,
                symbol=req.symbol.upper(),
                side=req.side,
                qty=qty,
                order_type=req.order_type,
                limit_price=req.limit_price,
                status=OrderStatus.REJECTED,
                strategy=req.strategy,
                reason=f"{req.reason} | rejected: {exc}",
            )
        self._meta[str(raw.id)] = (req.strategy, req.reason)
        order = self._to_order(raw)
        applog.trade("broker.alpaca", f"Submitted {req.side.upper()} {qty} {req.symbol} ({req.strategy})")
        return order

    async def poll_fills(self) -> None:
        """Detect newly filled orders; call once per engine tick."""
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus

        after = datetime.now(UTC) - timedelta(hours=24)
        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, limit=200),
            )
        except Exception as exc:  # noqa: BLE001
            applog.warning("broker.alpaca", f"fill poll failed: {exc}")
            return
        for o in raw:
            oid = str(o.id)
            if oid in self._emitted_fill_ids:
                continue
            status = str(o.status).split(".")[-1].lower()
            if status != "filled" or not o.filled_avg_price:
                continue
            self._emitted_fill_ids.add(oid)
            strategy, reason = self._meta.get(oid, ("alpaca", ""))
            self._fills.append(
                Fill(
                    order_id=oid,
                    symbol=o.symbol,
                    side=OrderSide.BUY if "buy" in str(o.side).lower() else OrderSide.SELL,
                    qty=float(o.filled_qty or 0),
                    price=float(o.filled_avg_price),
                    strategy=strategy,
                    reason=reason,
                    ts=o.filled_at or datetime.now(UTC),
                )
            )

    def drain_fills(self) -> list[Fill]:
        fills, self._fills = self._fills, []
        return fills

    async def cancel(self, order_id: str) -> bool:
        try:
            await asyncio.to_thread(self._client.cancel_order_by_id, order_id)
            return True
        except Exception as exc:  # noqa: BLE001
            applog.warning("broker.alpaca", f"cancel {order_id} failed: {exc}")
            return False

    async def close_position(self, symbol: str, reason: str = "manual") -> Order | None:
        try:
            from alpaca.trading.requests import GetOrdersRequest
            from alpaca.trading.enums import QueryOrderStatus
            req = GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol.upper()])
            open_orders = await asyncio.to_thread(self._client.get_orders, req)
            for o in open_orders:
                await asyncio.to_thread(self._client.cancel_order_by_id, o.id)
            
            raw = await asyncio.to_thread(self._client.close_position, symbol.upper())
            self._meta[str(raw.id)] = ("engine", reason)
            applog.trade("broker.alpaca", f"Closing {symbol} ({reason})")
            return self._to_order(raw)
        except Exception as exc:  # noqa: BLE001
            applog.warning("broker.alpaca", f"close {symbol} failed: {exc}")
            return None

    async def flatten_all(self, reason: str = "flatten") -> list[Order]:
        try:
            await asyncio.to_thread(self._client.close_all_positions, cancel_orders=True)
            applog.trade("broker.alpaca", f"Flattened all positions ({reason})")
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.alpaca", f"flatten failed: {exc}")
        return []

    async def resize_protective_orders(self, symbol: str, new_qty: float) -> None:
        """Surgically resize open stop-loss/take-profit legs when scaling out."""
        from alpaca.trading.requests import GetOrdersRequest, ReplaceOrderRequest
        from alpaca.trading.enums import QueryOrderStatus

        if new_qty <= 0:
            return

        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol.upper()]),
            )
            for o in raw:
                # OTO/bracket legs are typically stop, stop_limit, or limit
                if str(o.type) in ("OrderType.STOP", "OrderType.STOP_LIMIT", "OrderType.LIMIT") or str(o.type).endswith("stop") or str(o.type).endswith("limit"):
                        try:
                            req = ReplaceOrderRequest(qty=int(new_qty))
                            await asyncio.to_thread(self._client.replace_order_by_id, str(o.id), req)
                            applog.info("broker.alpaca", f"Resized leg {str(o.id)[:8]} for {symbol} to {int(new_qty)} shares")
                        except Exception as e:
                            if "advanced orders" in str(e).lower() or "42210000" in str(e):
                                # Alpaca bracket limitation: cancel the advanced order and replace it with a simple order
                                await asyncio.to_thread(self._client.cancel_order_by_id, str(o.id))
                                from alpaca.trading.requests import LimitOrderRequest, StopOrderRequest
                                from alpaca.trading.enums import OrderSide as ASide, TimeInForce
                                side = ASide.BUY if str(o.side).lower() == "buy" else ASide.SELL
                                if "stop" in str(o.type).lower() and o.stop_price:
                                    new_req = StopOrderRequest(symbol=symbol.upper(), qty=int(new_qty), side=side, time_in_force=TimeInForce.DAY, stop_price=float(o.stop_price))
                                    await asyncio.to_thread(self._client.submit_order, new_req)
                                elif o.limit_price:
                                    new_req = LimitOrderRequest(symbol=symbol.upper(), qty=int(new_qty), side=side, time_in_force=TimeInForce.DAY, limit_price=float(o.limit_price))
                                    await asyncio.to_thread(self._client.submit_order, new_req)
                                applog.info("broker.alpaca", f"Replaced advanced leg {str(o.id)[:8]} with simple order for {int(new_qty)} shares")
                            else:
                                raise
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.alpaca", f"Failed to resize protective orders for {symbol}: {exc}")
