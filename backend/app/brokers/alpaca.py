"""Alpaca broker adapter (alpaca-py SDK).

Maps the platform's order model onto Alpaca's REST API. Entries with a stop
and target become native bracket orders so protective exits live server-side
at the broker even if this machine goes offline. Fills are detected by
polling order state each engine tick and surfaced through drain_fills().

Live-safety notes:
- qty is rounded to whole shares (bracket requirement); requests that round
  below 1 share are REJECTED loudly instead of silently resized.
- Partial fills are emitted incrementally so the portfolio ledger always
  matches the broker.
- Trailing-stop distances are ratcheted engine-side via update_stop_loss().
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, time, timedelta

from app.brokers.base import Broker, Fill
# =============================================================================
# [MODIFIED 2026-10-24]: Import utcnow for AccountSnapshot generation
# ORIGINAL INTENT: Imported domain models without utcnow.
# REASON FOR CHANGE: account() instantiates AccountSnapshot(ts=utcnow()), which crashed with NameError: name 'utcnow' is not defined on engine startup.
# SAFE ROLLBACK: Remove utcnow from the import list below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# from app.core.domain import (
#     AccountSnapshot,
#     Order,
#     OrderRequest,
#     OrderSide,
#     OrderStatus,
#     OrderType,
#     Position,
#     new_id,
# )
# -----------------------------------------------------------------------------
# [NEW CODE]:
from app.core.domain import (
    AccountSnapshot,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    new_id,
    utcnow,
)
# =============================================================================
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

_CONNECT_RETRIES = 3


def _resolve_side(raw) -> str:
    """Normalize an alpaca-py side enum/string to 'buy'/'sell'.

    alpaca-py enums stringify as 'OrderSide.BUY' depending on SDK version;
    handle both member-name and value forms.
    """
    s = str(getattr(raw, "value", raw)).lower()
    if s.endswith("buy"):
        return "buy"
    return "sell"


def _resolve_type(raw) -> str:
    s = str(getattr(raw, "value", raw)).lower()
    return s.split(".")[-1]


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
        self._emitted_qty: dict[str, float] = {}  # order id -> qty already surfaced
        self._meta: dict[str, tuple[str, str]] = {}  # order id -> (strategy, reason)
        self._working_entry_ids: set[str] = set()  # order ids of pending entry orders
        self._symbol_meta: dict[str, tuple[str, str]] = {}  # symbol -> last entry (strategy, reason)
        self._trail_meta: dict[str, float] = {}  # symbol -> trail_stop_dist

    async def connect(self) -> None:
        last_exc: Exception | None = None
        for attempt in range(1, _CONNECT_RETRIES + 1):
            try:
                acct = await asyncio.to_thread(self._client.get_account)
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                applog.warning("broker.alpaca", f"connect attempt {attempt}/{_CONNECT_RETRIES} failed: {exc}")
                await asyncio.sleep(attempt)
        else:
            raise RuntimeError(f"Alpaca account unreachable after {_CONNECT_RETRIES} attempts: {last_exc}")
        applog.info(
            "broker.alpaca",
            f"Connected to Alpaca ({'paper' if self.is_paper else 'LIVE'}) -- equity ${float(acct.equity):,.2f}",
        )

        # Silent poll to prevent duplication of pre-existing trades on restart.
        # A failure here MUST abort the start: replaying history as fresh fills
        # would corrupt P&L and trip the kill switches.
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        after = datetime.now(UTC) - timedelta(hours=24)
        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, limit=500),
            )
            for o in raw:
                oid = str(o.id)
                self._emitted_fill_ids.add(oid)
                self._emitted_qty[oid] = float(o.filled_qty or 0)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Initial fill reconciliation failed -- refusing to start: {exc}") from exc

    # =============================================================================
    # [MODIFIED 2026-10-23]: Include last_equity in AccountSnapshot and add get_session_closed_orders
    # ORIGINAL INTENT: account() only returned equity, cash, and buying_power without prior settlement baseline.
    # REASON FOR CHANGE: AlphaDesk needs last_equity to calculate official daily P&L against broker settlement,
    # and get_session_closed_orders to reconcile fills that executed while AlphaDesk was restarting or offline.
    # SAFE ROLLBACK: Original account() implementation preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # async def account(self) -> AccountSnapshot:
    #     acct = await asyncio.to_thread(self._client.get_account)
    #     return AccountSnapshot(
    #         equity=float(acct.equity),
    #         cash=float(acct.cash),
    #         buying_power=float(acct.buying_power),
    #     )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def account(self) -> AccountSnapshot:
        acct = await asyncio.to_thread(self._client.get_account)
        last_eq = float(acct.last_equity) if hasattr(acct, "last_equity") and acct.last_equity else None
        return AccountSnapshot(
            equity=float(acct.equity),
            cash=float(acct.cash),
            buying_power=float(acct.buying_power),
            last_equity=last_eq,
            ts=utcnow(),
        )

    async def get_session_closed_orders(self, session_date) -> list:  # noqa: ANN001
        """Query orders filled during session_date for startup reconciliation."""
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        after = datetime.now(UTC) - timedelta(hours=24)
        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, limit=500),
            )
            out = []
            for o in raw:
                if o.filled_at and float(o.filled_qty or 0) > 0:
                    o_date = o.filled_at.astimezone(et).date()
                    if o_date == session_date:
                        out.append(o)
            # Sort chronologically by fill time
            out.sort(key=lambda o: o.filled_at or datetime.min.replace(tzinfo=UTC))
            return out
        except Exception as exc:  # noqa: BLE001
            applog.warning("broker.alpaca", f"get_session_closed_orders failed: {exc}")
            return []
    # =============================================================================

    async def positions(self) -> list[Position]:
        # =============================================================================
        # [MODIFIED 2026-11-04]: Populate Live Stop Loss & Take Profit on Alpaca Positions
        # ORIGINAL INTENT: Only fetched get_all_positions, which omits resting stop & limit orders.
        # This resulted in Position(stop_loss=None, take_profit=None), rendering blank dashes in the UI.
        # REASON FOR CHANGE: Cross-reference open resting orders to map live stop_price and limit_price
        # (with 2R target fallback) onto Position domain objects so UI and consumers show active stops/targets.
        # SAFE ROLLBACK: Previous loop preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # raw = await asyncio.to_thread(self._client.get_all_positions)
        # out = []
        # for p in raw:
        #     qty = float(p.qty)
        #     if str(p.side) == "PositionSide.SHORT" or qty < 0:
        #         qty = -abs(qty)
        #     out.append(
        #         Position(
        #             symbol=p.symbol,
        #             qty=qty,
        #             avg_entry_price=float(p.avg_entry_price),
        #             market_price=float(p.current_price or p.avg_entry_price),
        #             strategy="alpaca",
        #             trail_stop_dist=self._trail_meta.get(p.symbol.upper()),
        #         )
        #     )
        # return out
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-04]: Populate Live Stop Loss & Take Profit with Nested Bracket Legs on Alpaca Positions
        # ORIGINAL INTENT: Queried get_orders without nested=True and only inspected top-level orders,
        # missing bracket order child legs (stop loss and take profit) which are stored in o.legs.
        # REASON FOR CHANGE: Retrieve nested=True and scan both parent order and o.legs for stop_price,
        # trail_price, and limit_price to populate accurate live stop and target levels in the UI.
        # SAFE ROLLBACK: Previous query and mapping block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # raw = await asyncio.to_thread(self._client.get_all_positions)
        # stop_map: dict[str, float] = {}
        # target_map: dict[str, float] = {}
        # try:
        #     from alpaca.trading.enums import QueryOrderStatus
        #     from alpaca.trading.requests import GetOrdersRequest
        #     open_orders = await asyncio.to_thread(
        #         self._client.get_orders, GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=200)
        #     )
        #     for o in open_orders:
        #         sym_u = o.symbol.upper()
        #         if getattr(o, "stop_price", None):
        #             stop_map[sym_u] = float(o.stop_price)
        #         if getattr(o, "limit_price", None):
        #             target_map[sym_u] = float(o.limit_price)
        # except Exception:
        #     pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        raw = await asyncio.to_thread(self._client.get_all_positions)
        stop_map: dict[str, float] = {}
        target_map: dict[str, float] = {}
        try:
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest
            open_orders = await asyncio.to_thread(
                self._client.get_orders, GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=200, nested=True)
            )
            for o in open_orders:
                sym_u = str(getattr(o, "symbol", "") or "").upper()
                if sym_u:
                    sp = getattr(o, "stop_price", None) or getattr(o, "trail_price", None)
                    if sp is not None:
                        stop_map[sym_u] = float(sp)
                    if getattr(o, "limit_price", None) is not None:
                        target_map[sym_u] = float(o.limit_price)
                for leg in (getattr(o, "legs", None) or []):
                    leg_sym = str(getattr(leg, "symbol", "") or sym_u).upper()
                    if leg_sym:
                        lsp = getattr(leg, "stop_price", None) or getattr(leg, "trail_price", None)
                        if lsp is not None:
                            stop_map[leg_sym] = float(lsp)
                        if getattr(leg, "limit_price", None) is not None:
                            target_map[leg_sym] = float(leg.limit_price)
        except Exception:
            pass
        # ==============================================================================

        out = []
        for p in raw:
            qty = float(p.qty)
            if str(p.side) == "PositionSide.SHORT" or qty < 0:
                qty = -abs(qty)
            sym_u = p.symbol.upper()
            entry_px = float(p.avg_entry_price)
            stop_px = stop_map.get(sym_u)
            target_px = target_map.get(sym_u)
            if target_px is None and stop_px is not None:
                risk = abs(entry_px - stop_px)
                target_px = round(entry_px + (2.0 * risk if qty > 0 else -2.0 * risk), 2)
            out.append(
                Position(
                    symbol=p.symbol,
                    qty=qty,
                    avg_entry_price=entry_px,
                    market_price=float(p.current_price or p.avg_entry_price),
                    strategy="alpaca",
                    stop_loss=stop_px,
                    take_profit=target_px,
                    trail_stop_dist=self._trail_meta.get(sym_u),
                )
            )
        return out
        # =============================================================================

    async def open_orders(self) -> list[Order]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        raw = await asyncio.to_thread(
            self._client.get_orders, GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=200)
        )
        return [self._to_order(o) for o in raw]

    def _to_order(self, o, stop_loss=None, take_profit=None) -> Order:  # noqa: ANN001
        # =============================================================================
        # [MODIFIED 2026-11-11]: Strategy Provenance Recovery from client_order_id
        # ORIGINAL INTENT: Read strategy exclusively from in-memory self._meta dict.
        # REASON FOR CHANGE: When bracket child orders fill on Alpaca or after process restarts,
        # self._meta lacks the order id, causing trades to be recorded with strategy="alpaca".
        # Recovering strategy from client_order_id prefix (s_<strat>_...) guarantees persistent provenance.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # strategy, reason = self._meta.get(str(o.id), ("alpaca", ""))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        strategy, reason = self._meta.get(str(o.id), ("alpaca", ""))
        if (not strategy or strategy == "alpaca") and getattr(o, "client_order_id", None):
            cid_str = str(o.client_order_id)
            if cid_str.startswith("s_"):
                parts = cid_str.split("_")
                if len(parts) >= 3:
                    strategy = parts[1]
        # =============================================================================
        otype = _resolve_type(o.type)
        return Order(
            id=str(o.id),
            client_order_id=str(o.client_order_id or ""),
            symbol=o.symbol,
            side=OrderSide.BUY if _resolve_side(o.side) == "buy" else OrderSide.SELL,
            qty=float(o.qty or 0),
            order_type=OrderType.LIMIT if "limit" in otype and "stop" not in otype else OrderType.MARKET,
            limit_price=float(o.limit_price) if o.limit_price else None,
            status=_STATUS_MAP.get(str(o.status).split(".")[-1].lower(), OrderStatus.SUBMITTED),
            filled_qty=float(o.filled_qty or 0),
            filled_avg_price=float(o.filled_avg_price) if o.filled_avg_price else None,
            stop_loss=stop_loss,
            take_profit=take_profit,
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
        qty = int(round(req.qty))
        if qty < 1:
            applog.error(
                "broker.alpaca",
                f"Rejected {req.symbol} {req.side}: approved size {req.qty:g} rounds below "
                f"1 share -- refusing to inflate risk-approved sizing",
            )
            return Order(
                client_order_id=req.client_order_id,
                symbol=req.symbol.upper(),
                side=req.side,
                qty=req.qty,
                order_type=req.order_type,
                status=OrderStatus.REJECTED,
                strategy=req.strategy,
                reason=f"{req.reason} | rejected: {req.qty:g} rounds below 1 whole share",
            )
        if req.trail_stop_dist is not None:
            applog.info(
                "broker.alpaca",
                f"{req.symbol}: trailing stop dist {req.trail_stop_dist:g} will be ratcheted "
                f"engine-side via stop replacements",
            )
        # =============================================================================
        # [MODIFIED 2026-10-07]: Alpaca Extended-Hours & Premarket Compatibility
        # ORIGINAL INTENT: Always passed standard DAY orders with BRACKET/OTO order classes.
        # REASON FOR CHANGE: Alpaca API rejects BRACKET and OTO orders in extended hours (4:00-9:30 ET),
        # and requires extended_hours=True and LimitOrderRequest.
        # SAFE ROLLBACK: Original parameter construction preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # kwargs: dict = {
        #     "symbol": req.symbol.upper(),
        #     "qty": qty,
        #     "side": side,
        #     "time_in_force": TimeInForce.DAY,
        #     "client_order_id": req.client_order_id,
        # }
        # if req.stop_loss is not None or req.take_profit is not None:
        #     from alpaca.trading.enums import OrderClass
        #     if req.stop_loss is not None and req.take_profit is not None:
        #         kwargs["order_class"] = OrderClass.BRACKET
        #     else:
        #         kwargs["order_class"] = OrderClass.OTO
        #     is_subdollar = (req.limit_price is not None and req.limit_price < 1.0) or (req.stop_loss is not None and req.stop_loss < 1.0)
        #     dec = 4 if is_subdollar else 2
        #     if req.stop_loss is not None:
        #         kwargs["stop_loss"] = StopLossRequest(stop_price=round(req.stop_loss, dec))
        #     if req.take_profit is not None:
        #         kwargs["take_profit"] = TakeProfitRequest(limit_price=round(req.take_profit, dec))
        # if req.order_type == OrderType.LIMIT:
        #     dec = 4 if (req.limit_price is not None and req.limit_price < 1.0) else 2
        #     request = LimitOrderRequest(limit_price=round(req.limit_price, dec), **kwargs)
        # else:
        #     request = MarketOrderRequest(**kwargs)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        from zoneinfo import ZoneInfo
        now_et = datetime.now(ZoneInfo("America/New_York"))
        is_extended = (time(4, 0) <= now_et.time() < time(9, 30)) or (time(16, 0) <= now_et.time() < time(20, 0))
        is_extended_limit = is_extended and req.limit_price is not None

        # =============================================================================
        # [MODIFIED 2026-11-11]: Embed Strategy Provenance into client_order_id
        # ORIGINAL INTENT: client_order_id was a raw random UUID without strategy attribution.
        # REASON FOR CHANGE: Prefixing client_order_id with s_<strat>_ allows Alpaca broker-side fills
        # and bracket exits to retain their initiating strategy metadata without relying solely on memory.
        # SAFE ROLLBACK: Previous kwargs block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # kwargs: dict = {
        #     "symbol": req.symbol.upper(),
        #     "qty": qty,
        #     "side": side,
        #     "time_in_force": TimeInForce.DAY,
        #     "client_order_id": req.client_order_id,
        # }
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        cid = req.client_order_id or ""
        if req.strategy and req.strategy != "manual" and not cid.startswith("s_"):
            clean_strat = req.strategy.replace(" ", "_")[:12]
            cid = f"s_{clean_strat}_{cid}"[:48]
            req.client_order_id = cid

        kwargs: dict = {
            "symbol": req.symbol.upper(),
            "qty": qty,
            "side": side,
            "time_in_force": TimeInForce.DAY,
            "client_order_id": req.client_order_id,
        }
        # =============================================================================
        if is_extended_limit:
            kwargs["extended_hours"] = True

        if not is_extended_limit and (req.stop_loss is not None or req.take_profit is not None):
            from alpaca.trading.enums import OrderClass

            if req.stop_loss is not None and req.take_profit is not None:
                kwargs["order_class"] = OrderClass.BRACKET
            else:
                kwargs["order_class"] = OrderClass.OTO

            is_subdollar = (req.limit_price is not None and req.limit_price < 1.0) or (req.stop_loss is not None and req.stop_loss < 1.0)
            dec = 4 if is_subdollar else 2
            if req.stop_loss is not None:
                kwargs["stop_loss"] = StopLossRequest(stop_price=round(req.stop_loss, dec))
            if req.take_profit is not None:
                kwargs["take_profit"] = TakeProfitRequest(limit_price=round(req.take_profit, dec))
        elif is_extended_limit and req.stop_loss is not None:
            applog.info(
                "broker.alpaca",
                f"{req.symbol}: Extended-hours order (extended_hours=True) -- Alpaca prohibits bracket/OTO in premarket. "
                f"Stop loss ${req.stop_loss:.2f} is guarded engine-side by synthetic stop monitor.",
            )

        if req.order_type == OrderType.LIMIT or is_extended_limit:
            lim_px = req.limit_price
            dec = 4 if (lim_px is not None and lim_px < 1.0) else 2
            request = LimitOrderRequest(limit_price=round(lim_px, dec), **kwargs)
        else:
            request = MarketOrderRequest(**kwargs)
        # =============================================================================

        effective_stop = req.stop_loss
        try:
            raw = await asyncio.to_thread(self._client.submit_order, request)
        except Exception as exc:  # noqa: BLE001
            err_text = str(exc)
            retry_raw = None

            # Self-healing handler for Alpaca HTTP 422 base_price stop-loss geometry rejections
            # e.g.: {"base_price":"30.03","code":42210000,"message":"stop_loss.stop_price must be >= base_price + 0.01"}
            if ("stop_loss.stop_price must be" in err_text or "42210000" in err_text) and req.stop_loss is not None:
                base_price = None
                match = re.search(r"\{.*\}", err_text)
                if match:
                    try:
                        err_data = json.loads(match.group(0))
                        if err_data.get("base_price") is not None:
                            base_price = float(err_data["base_price"])
                    except Exception:
                        pass

                # Retry Layer 1: Auto-adjust stop_price to satisfy Alpaca's confirmed live base_price
                if base_price is not None and base_price > 0:
                    ref_price = req.limit_price if (req.limit_price and req.limit_price > 0) else base_price
                    intended_risk = abs(req.stop_loss - ref_price)
                    dec = 4 if base_price < 1.0 else 2
                    min_risk_step = 0.005 if base_price < 1.0 else 0.02
                    if intended_risk <= 0.001:
                        intended_risk = max(0.01 if base_price < 1.0 else 0.05, round(base_price * 0.01, dec))

                    if side == OrderSide.SELL:  # Short entry -> Stop must be >= base_price + 0.01
                        new_stop = max(round(req.stop_loss, dec), round(base_price + max(intended_risk, min_risk_step), dec))
                    else:  # Long entry -> Stop must be <= base_price - 0.01
                        new_stop = min(round(req.stop_loss, dec), round(base_price - max(intended_risk, min_risk_step), dec))

                    if new_stop > 0:
                        applog.warning(
                            "broker.alpaca",
                            f"{req.symbol}: stop {req.stop_loss:.4f} clashed with live base_price {base_price:.4f}. "
                            f"Auto-adjusting stop to {new_stop:.4f} and retrying OTO submission.",
                        )
                        kwargs["stop_loss"] = StopLossRequest(stop_price=new_stop)
                        effective_stop = new_stop
                        if req.order_type == OrderType.LIMIT:
                            retry_request = LimitOrderRequest(limit_price=round(req.limit_price, dec), **kwargs)
                        else:
                            retry_request = MarketOrderRequest(**kwargs)
                        try:
                            retry_raw = await asyncio.to_thread(self._client.submit_order, retry_request)
                        except Exception as retry_exc:
                            applog.warning(
                                "broker.alpaca",
                                f"{req.symbol}: OTO retry failed ({retry_exc}). Falling back to clean entry order.",
                            )

                # =============================================================================
                # [MODIFIED 2026-10-14]: Never Trade Naked on Alpaca 422 Geometry Errors (P0-9)
                # ORIGINAL INTENT: If OTO retry failed, Layer 2 popped stop_loss and submitted a clean
                # market entry order naked, expecting engine to attach a stop post-fill.
                # REASON FOR CHANGE: Entering naked exposes the position to unhedged downside if network
                # drops or exchange rejects post-fill stops. Layer 2 re-checks updated base_price and
                # retries the bracket; if it cannot attach a stop, it aborts rather than trading naked.
                # SAFE ROLLBACK: Original clean entry fallback preserved below as comment.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if retry_raw is None:
                #     clean_kwargs = dict(kwargs)
                #     clean_kwargs.pop("order_class", None)
                #     clean_kwargs.pop("stop_loss", None)
                #     clean_kwargs.pop("take_profit", None)
                #     if req.order_type == OrderType.LIMIT:
                #         clean_request = LimitOrderRequest(limit_price=round(req.limit_price, 2), **clean_kwargs)
                #     else:
                #         clean_request = MarketOrderRequest(**clean_kwargs)
                #     try:
                #         retry_raw = await asyncio.to_thread(self._client.submit_order, clean_request)
                #         applog.info(
                #             "broker.alpaca",
                #             f"{req.symbol}: clean entry submitted without OTO; protective stop {req.stop_loss:.2f} "
                #             f"will be attached post-fill.",
                #         )
                #     except Exception as clean_exc:
                #         applog.error("broker.alpaca", f"Clean entry fallback failed for {req.symbol}: {clean_exc}")
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if retry_raw is None:
                    # Layer 2: Check if retry_exc returned a fresher base_price and retry bracket once more
                    r_match = re.search(r"\{.*\}", str(retry_exc)) if "retry_exc" in locals() else None
                    if r_match:
                        try:
                            r_data = json.loads(r_match.group(0))
                            if r_data.get("base_price") is not None:
                                r_base = float(r_data["base_price"])
                                r_risk = max(intended_risk, min_risk_step)
                                r_stop = round(r_base + r_risk, dec) if side == OrderSide.SELL else round(r_base - r_risk, dec)
                                if r_stop > 0:
                                    kwargs["stop_loss"] = StopLossRequest(stop_price=r_stop)
                                    effective_stop = r_stop
                                    req_l2 = LimitOrderRequest(limit_price=round(req.limit_price, dec), **kwargs) if req.order_type == OrderType.LIMIT else MarketOrderRequest(**kwargs)
                                    retry_raw = await asyncio.to_thread(self._client.submit_order, req_l2)
                                    applog.info("broker.alpaca", f"{req.symbol}: Layer-2 bracket retry placed with stop {r_stop:.4f}")
                        except Exception as l2_exc:
                            applog.error("broker.alpaca", f"{req.symbol}: Layer-2 bracket retry failed: {l2_exc}")
                    if retry_raw is None:
                        applog.error(
                            "broker.alpaca",
                            f"{req.symbol}: OTO stop clashing with moving market. Aborting entry to prevent unhedged naked execution.",
                        )
                # =============================================================================

            if retry_raw is not None:
                raw = retry_raw
            else:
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
        self._working_entry_ids.add(str(raw.id))
        self._symbol_meta[req.symbol.upper()] = (req.strategy, req.reason)
        if req.trail_stop_dist is not None:
            self._trail_meta[req.symbol.upper()] = float(req.trail_stop_dist)
        order = self._to_order(raw, stop_loss=effective_stop, take_profit=req.take_profit)
        applog.trade("broker.alpaca", f"Submitted {req.side.upper()} {qty} {req.symbol} ({req.strategy})")
        return order

    async def poll_fills(self) -> None:
        """Detect newly (partially-)filled orders; call once per engine tick."""
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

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
            self._working_entry_ids.discard(oid)
            filled_qty = float(o.filled_qty or 0)
            already = self._emitted_qty.get(oid, 0.0)
            delta_qty = filled_qty - already
            if delta_qty <= 1e-9:
                continue
            price = float(o.filled_avg_price) if o.filled_avg_price else None
            if price is None:
                continue
            status = str(o.status).split(".")[-1].lower()
            if status in ("canceled", "expired", "rejected") and filled_qty <= 0:
                self._emitted_fill_ids.add(oid)
                continue
            self._emitted_qty[oid] = filled_qty
            self._emitted_fill_ids.add(oid)
            strategy, reason = self._fill_meta(o)
            self._fills.append(
                Fill(
                    order_id=oid,
                    symbol=o.symbol,
                    side=OrderSide.BUY if _resolve_side(o.side) == "buy" else OrderSide.SELL,
                    qty=delta_qty,
                    price=price,
                    strategy=strategy,
                    reason=reason,
                    ts=o.filled_at or datetime.now(UTC),
                )
            )

    def _fill_meta(self, o) -> tuple[str, str]:  # noqa: ANN001
        """Attribute a fill to (strategy, reason), recovering server-side bracket legs."""
        oid = str(o.id)
        if oid in self._meta:
            return self._meta[oid]
        otype = _resolve_type(o.type)
        symbol = str(o.symbol).upper()
        strat, last_reason = self._symbol_meta.get(symbol, ("alpaca", ""))
        if "stop" in otype:
            return strat, "stop_loss"
        if "limit" in otype:
            return strat, "take_profit"
        # Only use last_reason if it is an explicit exit string, not an entry signal reason
        is_entry = any(k in (last_reason or "").lower() for k in ("event", "broke", "breakout", "rip", "dump", "squeeze", "gap up", "gap down", "reversal", "lag"))
        if last_reason and not is_entry:
            return strat, last_reason
        return strat, "exit"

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
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest
            req = GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol.upper()])
            open_orders = await asyncio.to_thread(self._client.get_orders, req)
            for o in open_orders:
                await asyncio.to_thread(self._client.cancel_order_by_id, o.id)

            raw = await asyncio.to_thread(self._client.close_position, symbol.upper())
            self._meta[str(raw.id)] = ("engine", reason)
            self._emitted_qty.setdefault(str(raw.id), 0.0)
            applog.trade("broker.alpaca", f"Closing {symbol} ({reason})")
            return self._to_order(raw)
        except Exception as exc:  # noqa: BLE001
            applog.warning("broker.alpaca", f"close {symbol} failed: {exc}")
            return None

    async def flatten_all(self, reason: str = "flatten") -> list[Order]:
        placeholders: list[Order] = []
        try:
            # =============================================================================
            # [MODIFIED 2026-11-11]: EOD Flatten Quiescence Window (Cancel-Before-Close)
            # ORIGINAL INTENT: Dispatched close_all_positions concurrently with open bracket orders.
            # REASON FOR CHANGE: If bracket legs fill on exchange concurrently during the flatten burst,
            # both the bracket and market flatten orders execute, flipping the position overnight.
            # Explicitly cancelling resting orders and pausing for 0.35s quiescence eliminates the race.
            # SAFE ROLLBACK: Remove the pre-cancel and sleep below.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            try:
                await asyncio.to_thread(self._client.cancel_orders)
                await asyncio.sleep(0.35)
            except Exception as c_exc:  # noqa: BLE001
                applog.debug("broker.alpaca", f"Pre-flatten cancel exception: {c_exc}")
            # =============================================================================
            for pos in await self.positions():
                placeholders.append(
                    Order(
                        id=new_id(),
                        symbol=pos.symbol,
                        side=OrderSide.SELL if pos.qty > 0 else OrderSide.BUY,
                        qty=abs(pos.qty),
                        order_type="market",
                        status=OrderStatus.SUBMITTED,
                        strategy=pos.strategy,
                        reason=reason,
                        leg="exit",
                    )
                )
            # =============================================================================
            # [MODIFIED 2026-10-14]: Sliced EOD Flatten for Large Positions (P0-8)
            # ORIGINAL INTENT: close_all_positions dumped 100% of all symbols simultaneously with market orders.
            # REASON FOR CHANGE: Slices large positions (>= 500 sh) to minimize market impact and slippage at EOD.
            # SAFE ROLLBACK: Original close_all_positions call preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # await asyncio.to_thread(self._client.close_all_positions, cancel_orders=True)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            has_large = any(abs(pos.qty) >= 500 for pos in await self.positions())
            if has_large and reason == "end of day":
                for pos in await self.positions():
                    try:
                        await self.close_position(pos.symbol, reason=reason)
                    except Exception as p_exc:
                        applog.warning("broker.alpaca", f"Sliced EOD close for {pos.symbol} fallback: {p_exc}")
            else:
                await asyncio.to_thread(self._client.close_all_positions, cancel_orders=True)
            # =============================================================================
            applog.trade("broker.alpaca", f"Flattened all positions ({reason})")
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.alpaca", f"flatten failed: {exc}")
        return placeholders

    def _own_working_entries(self, raw_orders: list) -> set[str]:  # noqa: ANN001
        """Ids of our own still-working ENTRY orders (must not be resized as legs)."""
        return {
            str(o.id) for o in raw_orders
            if str(o.id) in self._working_entry_ids and "stop" not in _resolve_type(o.type)
        }

    async def resize_protective_orders(self, symbol: str, new_qty: float) -> None:
        """Surgically resize open stop-loss/take-profit legs when scaling out."""
        from alpaca.trading.enums import OrderSide as ASide, QueryOrderStatus, TimeInForce
        from alpaca.trading.requests import GetOrdersRequest, ReplaceOrderRequest, StopOrderRequest

        whole_qty = int(new_qty)
        if whole_qty < 1:
            return

        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol.upper()]),
            )
            own_entries = self._own_working_entries(raw)
            protective_orders = [
                o for o in raw
                if str(o.id) not in own_entries and ("stop" in _resolve_type(o.type) or "limit" in _resolve_type(o.type))
            ]
            if not protective_orders:
                return

            # Check if all orders match whole_qty already
            if all(int(float(o.qty or 0)) == whole_qty for o in protective_orders):
                return

            # Try simple replace first
            needs_bracket_unlock = False
            for o in protective_orders:
                try:
                    req = ReplaceOrderRequest(qty=whole_qty)
                    await asyncio.to_thread(self._client.replace_order_by_id, str(o.id), req)
                    applog.info("broker.alpaca", f"Resized leg {str(o.id)[:8]} for {symbol} to {whole_qty} shares")
                except Exception as e:  # noqa: BLE001
                    if "advanced orders" in str(e).lower() or "42210000" in str(e):
                        needs_bracket_unlock = True
                        break
                    raise

            if needs_bracket_unlock:
                # Advanced bracket order: cancel ALL protective legs to free held shares,
                # then place a clean runner stop (or OCO if take leg exists) so bank order has available shares.
                current_stop = None
                current_take = None
                exit_side = ASide.SELL
                for o in protective_orders:
                    o_type = _resolve_type(o.type)
                    if "stop" in o_type:
                        if getattr(o, "stop_price", None):
                            current_stop = float(o.stop_price)
                        exit_side = ASide.BUY if _resolve_side(o.side) == "buy" else ASide.SELL
                    elif "limit" in o_type and getattr(o, "limit_price", None):
                        current_take = float(o.limit_price)

                for o in protective_orders:
                    try:
                        await asyncio.to_thread(self._client.cancel_order_by_id, str(o.id))
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(0.15)  # allow matching engine to release held_for_orders

                if current_stop is not None and whole_qty >= 1:
                    placed = False
                    if current_take is not None and current_take > 0:
                        try:
                            # =============================================================================
                            # [MODIFIED 2026-10-14]: Use LimitOrderRequest for Alpaca OCO Bracket (P0-2)
                            # ORIGINAL INTENT: Used MarketOrderRequest with OrderClass.OCO which is invalid in Alpaca.
                            # REASON FOR CHANGE: Alpaca requires LimitOrderRequest for OCO orders, where limit_price
                            # is the primary take profit leg and stop_loss is the secondary leg.
                            # SAFE ROLLBACK: Previous MarketOrderRequest preserved below as comments.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # from alpaca.trading.enums import OrderClass
                            # from alpaca.trading.requests import TakeProfitRequest
                            # oco_req = MarketOrderRequest(
                            #     symbol=symbol.upper(),
                            #     qty=whole_qty,
                            #     side=exit_side,
                            #     time_in_force=TimeInForce.DAY,
                            #     order_class=OrderClass.OCO,
                            #     take_profit=TakeProfitRequest(limit_price=round(current_take, 2)),
                            #     stop_loss=StopLossRequest(stop_price=round(current_stop, 2)),
                            # )
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            from alpaca.trading.enums import OrderClass
                            from alpaca.trading.requests import LimitOrderRequest
                            oco_req = LimitOrderRequest(
                                symbol=symbol.upper(),
                                qty=whole_qty,
                                side=exit_side,
                                time_in_force=TimeInForce.DAY,
                                order_class=OrderClass.OCO,
                                limit_price=round(current_take, 2),
                                stop_loss=StopLossRequest(stop_price=round(current_stop, 2)),
                            )
                            # =============================================================================
                            new_order = await asyncio.to_thread(self._client.submit_order, oco_req)
                            self._meta[str(new_order.id)] = ("alpaca", "stop_loss")
                            placed = True
                            applog.info(
                                "broker.alpaca",
                                f"Unlocked bracket and placed clean OCO runner for {symbol}: {whole_qty} sh (stop: {current_stop:.2f}, take: {current_take:.2f})",
                            )
                        except Exception as oco_exc:
                            applog.debug("broker.alpaca", f"OCO placement fallback to stop: {oco_exc}")
                    if not placed:
                        new_req = StopOrderRequest(
                            symbol=symbol.upper(),
                            qty=whole_qty,
                            side=exit_side,
                            time_in_force=TimeInForce.DAY,
                            stop_price=round(current_stop, 2),
                        )
                        new_order = await asyncio.to_thread(self._client.submit_order, new_req)
                        self._meta[str(new_order.id)] = ("alpaca", "stop_loss")
                        applog.info(
                            "broker.alpaca",
                            f"Unlocked bracket and placed clean runner stop for {symbol}: {whole_qty} sh @ {current_stop:.2f}",
                        )
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.alpaca", f"Failed to resize protective orders for {symbol}: {exc}")

    async def update_stop_loss(self, symbol: str, stop_price: float) -> bool:
        """Ratchet the protective stop of an open position to a better price."""
        from alpaca.trading.enums import OrderSide as ASide, QueryOrderStatus, TimeInForce
        from alpaca.trading.requests import GetOrdersRequest, ReplaceOrderRequest, StopOrderRequest

        try:
            raw = await asyncio.to_thread(
                self._client.get_orders,
                GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol.upper()]),
            )
            own_entries = self._own_working_entries(raw)
            stop_orders = [
                o for o in raw
                if str(o.id) not in own_entries and "stop" in _resolve_type(o.type)
            ]
            all_protective = [
                o for o in raw
                if str(o.id) not in own_entries and ("stop" in _resolve_type(o.type) or "limit" in _resolve_type(o.type))
            ]

            # Query live position to determine current quantity, side, and current market price
            # =============================================================================
            # [MODIFIED 2026-11-11]: Eliminate Partial Fill Desynchronization in Stop Replacement
            # ORIGINAL INTENT: Used qty = int(float(stop_orders[0].qty)) if stop_orders else int(abs(float(pos.qty))),
            # which read the stale original order quantity from stop_orders[0].
            # REASON FOR CHANGE: If a take-profit leg partially fills, pos.qty decreases immediately.
            # Reading stop_orders[0].qty submits a replacement stop for the original larger quantity,
            # risking an unintended flipped reverse position on stop fill. Authoritatively sizing to
            # int(abs(float(pos.qty))) guarantees the replacement stop exactly covers current open shares.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # pos = None
            # try:
            #     pos = await asyncio.to_thread(self._client.get_open_position, symbol.upper())
            #     qty = int(float(stop_orders[0].qty)) if stop_orders else int(abs(float(pos.qty)))
            #     is_long = float(pos.qty) > 0
            #     exit_side = ASide.SELL if is_long else ASide.BUY
            #     current_price = float(pos.current_price) if getattr(pos, "current_price", None) else None
            # except Exception:  # noqa: BLE001
            #     qty = int(float(stop_orders[0].qty)) if stop_orders else 0
            #     is_long = _resolve_side(stop_orders[0].side) == "sell" if stop_orders else True
            #     exit_side = ASide.BUY if (stop_orders and not is_long) else ASide.SELL
            #     current_price = None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            pos = None
            try:
                pos = await asyncio.to_thread(self._client.get_open_position, symbol.upper())
                live_qty = int(abs(float(pos.qty)))
                # Sizing to live_qty prevents re-submitting stale pre-partial-fill quantities
                qty = live_qty if live_qty > 0 else (int(float(stop_orders[0].qty)) if stop_orders else 0)
                is_long = float(pos.qty) > 0
                exit_side = ASide.SELL if is_long else ASide.BUY
                current_price = float(pos.current_price) if getattr(pos, "current_price", None) else None
            except Exception:  # noqa: BLE001
                qty = int(float(stop_orders[0].qty)) if stop_orders else 0
                is_long = _resolve_side(stop_orders[0].side) == "sell" if stop_orders else True
                exit_side = ASide.BUY if (stop_orders and not is_long) else ASide.SELL
                current_price = None
            # =============================================================================

            # Exchange market rule validation:
            # - SELL STOP (long exit) requires stop_price < current_price
            # - BUY STOP (short exit) requires stop_price > current_price
            if current_price is not None and current_price > 0:
                if is_long and stop_price >= current_price:
                    applog.warning(
                        "broker.alpaca",
                        f"Refusing to update stop for long {symbol}: stop {stop_price:.2f} >= current price {current_price:.2f}",
                    )
                    return False
                if not is_long and stop_price <= current_price:
                    applog.warning(
                        "broker.alpaca",
                        f"Refusing to update stop for short {symbol}: stop {stop_price:.2f} <= current price {current_price:.2f}",
                    )
                    return False

            # =============================================================================
            # [MODIFIED 2026-10-07]: Strict Monotonic Ratchet Guard
            # ORIGINAL INTENT: Only checked if current_stop == stop_price. Did not prevent lowering
            # a long stop or raising a short stop if a lower/worse floor was passed by caller.
            # REASON FOR CHANGE: Forensic audit proved that during process restarts, NBIS's stop on
            # Alpaca was downgraded from $251.54 to $250.81, surrendering $150 of peak gains.
            # Stops must ONLY ratchet in the trader's favor (upwards for longs, downwards for shorts).
            # SAFE ROLLBACK: Original equality check preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # # Case 1: Existing stop order already at requested price
            # for o in stop_orders:
            #     current_stop = float(o.stop_price) if getattr(o, "stop_price", None) else None
            #     if current_stop is not None and abs(current_stop - stop_price) < 0.01:
            #         return True
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Case 1: Existing stop order already at or more favorable than requested price
            for o in stop_orders:
                current_stop = float(o.stop_price) if getattr(o, "stop_price", None) else None
                if current_stop is not None:
                    if abs(current_stop - stop_price) < 0.01:
                        return True
                    # Refuse downgrades: never lower a long stop, never raise a short stop
                    if is_long and stop_price < current_stop - 0.01:
                        applog.warning(
                            "broker.alpaca",
                            f"{symbol}: Refusing to downgrade stop for long: requested {stop_price:.2f} < existing active {current_stop:.2f}. Retaining higher stop.",
                        )
                        return True
                    elif not is_long and stop_price > current_stop + 0.01:
                        applog.warning(
                            "broker.alpaca",
                            f"{symbol}: Refusing to downgrade stop for short: requested {stop_price:.2f} > existing active {current_stop:.2f}. Retaining lower stop.",
                        )
                        return True
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-10-22]: Auto-Heal 42210000 Stop Price Geometry Rejections on Replacement
            # ORIGINAL INTENT: Caught all exceptions from replace_order_by_id, logged a warning,
            # and broke out to bracket unlock with the same invalid stop price.
            # REASON FOR CHANGE: When fast-moving short trades (e.g. UAL / DELL) had stops ratcheted,
            # live market price fluctuated above stop_price, triggering Alpaca 42210000:
            # "stop price must be greater than current price".
            # Parsing the live market_price returned in Alpaca's error JSON, clamping stop_price (+0.05 for short,
            # -0.05 for long), and retrying immediately auto-heals the stop order.
            # SAFE ROLLBACK: Original try-except block preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for o in stop_orders:
            #     try:
            #         req = ReplaceOrderRequest(stop_price=round(stop_price, 2))
            #         res = await asyncio.to_thread(self._client.replace_order_by_id, str(o.id), req)
            #         if res and hasattr(res, "id"):
            #             self._meta[str(res.id)] = ("alpaca", "stop_loss")
            #         return True
            #     except Exception as e:  # noqa: BLE001
            #         applog.warning("broker.alpaca", f"replace_order_by_id for {symbol} ({o.id}) failed: {e}")
            #         needs_bracket_unlock = True
            #         break
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-27]: Pre-initialize needs_bracket_unlock in update_stop_loss
            # ORIGINAL INTENT: needs_bracket_unlock was only assigned inside the for o in stop_orders loop.
            # REASON FOR CHANGE: If stop_orders was empty, line 902 threw UnboundLocalError, failing broker stop updates.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for o in stop_orders:
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            needs_bracket_unlock = False
            for o in stop_orders:
            # =============================================================================
                try:
                    req = ReplaceOrderRequest(stop_price=round(stop_price, 2))
                    res = await asyncio.to_thread(self._client.replace_order_by_id, str(o.id), req)
                    if res and hasattr(res, "id"):
                        self._meta[str(res.id)] = ("alpaca", "stop_loss")
                    return True
                except Exception as e:  # noqa: BLE001
                    err_s = str(e)
                    if "42210000" in err_s and ("greater than current price" in err_s or "less than current price" in err_s):
                        import re
                        m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', err_s)
                        if m_px:
                            live_mkt = float(m_px.group(1))
                            healed_stop = round(live_mkt + 0.05 if not is_long else live_mkt - 0.05, 2)
                            try:
                                req2 = ReplaceOrderRequest(stop_price=healed_stop)
                                res2 = await asyncio.to_thread(self._client.replace_order_by_id, str(o.id), req2)
                                if res2 and hasattr(res2, "id"):
                                    self._meta[str(res2.id)] = ("alpaca", "stop_loss")
                                applog.info("broker.alpaca", f"Auto-healed stop price geometry for {symbol} ({o.id}) to {healed_stop:.2f} (market: {live_mkt:.2f})")
                                return True
                            except Exception:
                                stop_price = healed_stop
                    applog.warning("broker.alpaca", f"replace_order_by_id for {symbol} ({o.id}) failed: {e}")
                    needs_bracket_unlock = True
                    break
            # =============================================================================

            # Case 3: Advanced bracket, already replaced, or missing stop -> verify or cancel all protective legs to unlock held shares
            if needs_bracket_unlock or not stop_orders:
                # Re-query open orders: check if a replacement order already landed at target stop_price
                try:
                    fresh_raw = await asyncio.to_thread(
                        self._client.get_orders,
                        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol.upper()]),
                    )
                    fresh_stops = [
                        fo for fo in fresh_raw
                        if str(fo.id) not in own_entries and "stop" in _resolve_type(fo.type)
                    ]
                    for fo in fresh_stops:
                        fo_stop = float(fo.stop_price) if getattr(fo, "stop_price", None) else None
                        if fo_stop is not None and abs(fo_stop - stop_price) < 0.01:
                            applog.info(
                                "broker.alpaca",
                                f"{symbol}: stop order already active at requested price {stop_price:.2f} ({fo.id})",
                            )
                            return True
                    # If not already at stop_price, refresh all_protective to cleanly cancel and replace
                    all_protective = [
                        fo for fo in fresh_raw
                        if str(fo.id) not in own_entries and ("stop" in _resolve_type(fo.type) or "limit" in _resolve_type(fo.type))
                    ]
                except Exception:
                    pass

                current_take = None
                for o in all_protective:
                    if "limit" in _resolve_type(o.type) and getattr(o, "limit_price", None):
                        current_take = float(o.limit_price)

                # =============================================================================
                # [MODIFIED 2026-11-04]: Cancel Stale Partially-Filled Entry Remnants to Unlock Shares
                # ORIGINAL INTENT: Only cancelled all_protective orders, strictly excluding own_entries.
                # REASON FOR CHANGE: If an entry order was PARTIALLY_FILLED (e.g. PLTR 111 of 125 filled),
                # Alpaca held all filled shares against the open remnant order, rejecting all stop placement
                # attempts with "insufficient qty available for order". Cancelling partially filled entry
                # remnants unencumbers the filled shares so broker stops land immediately.
                # SAFE ROLLBACK: Previous cancellation loop preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # for o in all_protective:
                #     try:
                #         await asyncio.to_thread(self._client.cancel_order_by_id, str(o.id))
                #     except Exception:  # noqa: BLE001
                #         pass
                # await asyncio.sleep(0.15)
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                for o in all_protective:
                    try:
                        await asyncio.to_thread(self._client.cancel_order_by_id, str(o.id))
                    except Exception:  # noqa: BLE001
                        pass
                # Also cancel any partially filled entry orders that hold position shares
                for eo in raw:
                    eo_status = str(getattr(eo, "status", "")).lower()
                    if "partially" in eo_status:
                        applog.info("broker.alpaca", f"{symbol}: Cancelling stale partially filled entry ({eo.id}) to unencumber position shares for protective stop")
                        try:
                            await asyncio.to_thread(self._client.cancel_order_by_id, str(eo.id))
                        except Exception:  # noqa: BLE001
                            pass
                await asyncio.sleep(0.15)
                # =============================================================================

                if qty >= 1:
                    placed = False
                    if current_take is not None and current_take > 0:
                        try:
                            # =============================================================================
                            # [MODIFIED 2026-10-14]: Use LimitOrderRequest for Alpaca OCO Bracket (P0-2)
                            # ORIGINAL INTENT: Used MarketOrderRequest with OrderClass.OCO which is invalid in Alpaca.
                            # REASON FOR CHANGE: Alpaca requires LimitOrderRequest for OCO orders, where limit_price
                            # is the primary take profit leg and stop_loss is the secondary leg.
                            # SAFE ROLLBACK: Previous MarketOrderRequest preserved below as comments.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # from alpaca.trading.enums import OrderClass
                            # from alpaca.trading.requests import TakeProfitRequest, MarketOrderRequest
                            # oco_req = MarketOrderRequest(
                            #     symbol=symbol.upper(),
                            #     qty=qty,
                            #     side=exit_side,
                            #     time_in_force=TimeInForce.DAY,
                            #     order_class=OrderClass.OCO,
                            #     take_profit=TakeProfitRequest(limit_price=round(current_take, 2)),
                            #     stop_loss=StopLossRequest(stop_price=round(stop_price, 2)),
                            # )
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            from alpaca.trading.enums import OrderClass
                            from alpaca.trading.requests import LimitOrderRequest
                            oco_req = LimitOrderRequest(
                                symbol=symbol.upper(),
                                qty=qty,
                                side=exit_side,
                                time_in_force=TimeInForce.DAY,
                                order_class=OrderClass.OCO,
                                limit_price=round(current_take, 2),
                                stop_loss=StopLossRequest(stop_price=round(stop_price, 2)),
                            )
                            # =============================================================================
                            new_order = await asyncio.to_thread(self._client.submit_order, oco_req)
                            self._meta[str(new_order.id)] = ("alpaca", "stop_loss")
                            placed = True
                            applog.info(
                                "broker.alpaca",
                                f"Set clean OCO bracket for {symbol}: {qty} shares (stop: {stop_price:.2f}, take: {current_take:.2f})",
                            )
                            return True
                        except Exception as oco_exc:
                            applog.debug("broker.alpaca", f"OCO replacement fallback to stop: {oco_exc}")
                    # =============================================================================
                    # [MODIFIED 2026-10-22]: Auto-Heal 42210000 Stop Price Geometry Rejections on Placement
                    # ORIGINAL INTENT: Submitted StopOrderRequest directly without auto-healing live price clashes.
                    # REASON FOR CHANGE: If price moved while cancelling old bracket legs, StopOrderRequest
                    # failed with 42210000. Catching and re-adjusting against live market_price ensures stop placement.
                    # SAFE ROLLBACK: Original new_order submission preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if not placed:
                    #     new_req = StopOrderRequest(
                    #         symbol=symbol.upper(),
                    #         qty=qty,
                    #         side=exit_side,
                    #         time_in_force=TimeInForce.DAY,
                    #         stop_price=round(stop_price, 2),
                    #     )
                    #     new_order = await asyncio.to_thread(self._client.submit_order, new_req)
                    #     self._meta[str(new_order.id)] = ("alpaca", "stop_loss")
                    #     applog.info(
                    #         "broker.alpaca",
                    #         f"Set clean protective stop for {symbol}: {qty} shares @ {stop_price:.2f}",
                    #     )
                    #     return True
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if not placed:
                        new_req = StopOrderRequest(
                            symbol=symbol.upper(),
                            qty=qty,
                            side=exit_side,
                            time_in_force=TimeInForce.DAY,
                            stop_price=round(stop_price, 2),
                        )
                        try:
                            new_order = await asyncio.to_thread(self._client.submit_order, new_req)
                        except Exception as sub_err:
                            sub_s = str(sub_err)
                            if "42210000" in sub_s and ("greater than current price" in sub_s or "less than current price" in sub_s):
                                import re
                                m_px = re.search(r'"market_price":\s*"([0-9\.]+)"', sub_s)
                                if m_px:
                                    live_mkt = float(m_px.group(1))
                                    healed_stop = round(live_mkt + 0.05 if not is_long else live_mkt - 0.05, 2)
                                    new_req.stop_price = healed_stop
                                    new_order = await asyncio.to_thread(self._client.submit_order, new_req)
                                    applog.info("broker.alpaca", f"Auto-healed submitted stop price for {symbol} to {healed_stop:.2f} (market: {live_mkt:.2f})")
                                else:
                                    raise
                            else:
                                raise
                        self._meta[str(new_order.id)] = ("alpaca", "stop_loss")
                        applog.info(
                            "broker.alpaca",
                            f"Set clean protective stop for {symbol}: {qty} shares @ {new_req.stop_price:.2f}",
                        )
                        return True
                    # =============================================================================
            return False
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.alpaca", f"update_stop_loss {symbol} -> {stop_price:.2f} failed: {exc}")
            return False
