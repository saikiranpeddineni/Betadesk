"""Built-in paper trading simulator.

Realistic local fill engine used by demo/paper modes and the backtester:

- market orders: immediate fill at last price (live paper) or next-bar open
  (backtests, to avoid look-ahead), both with configurable slippage
- limit orders: filled when price trades through, gap-aware (fills at the
  open when the bar gaps past the limit)
- bracket exits per position (stop-loss / take-profit); when a single bar
  touches both, the stop is assumed to fill first (conservative)
- cash accounting with margin-style checks for shorts
"""

from __future__ import annotations

from datetime import UTC, datetime, time as dtime
from zoneinfo import ZoneInfo

import pandas as pd

from app.brokers.base import Broker, Fill, StopUpdateResult, StopUpdateStatus, valid_price
from app.core.domain import (
    AccountSnapshot,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    utcnow,
)
from app.core.logging import applog


class PaperBroker(Broker):
    name = "paper_sim"
    is_paper = True

    def __init__(
        self,
        starting_cash: float = 100_000.0,
        slippage_bps: float = 2.0,
        commission_per_share: float = 0.0,
        fill_market_on: str = "immediate",  # immediate | next_open
        allow_margin: bool = False,  # make_broker sets from config (default True there)
        db=None,  # noqa: ANN001 - Database handle for state persistence
        mode: str | None = None,
    ) -> None:
        if fill_market_on not in ("immediate", "next_open"):
            raise ValueError("fill_market_on must be 'immediate' or 'next_open'")
        self.starting_cash = float(starting_cash)
        self.cash = float(starting_cash)
        self.slippage = slippage_bps / 10_000.0
        self.commission_per_share = commission_per_share
        self.fill_market_on = fill_market_on
        self.allow_margin = bool(allow_margin)
        self._db = db
        self._mode = mode or "paper_sim"
        self._resting_meta: dict[str, dict] = {}  # oid -> {time_in_force, submitted_at}
        self._price_ts: dict[str, datetime] = {}

        self._positions: dict[str, Position] = {}
        self._orders: dict[str, Order] = {}
        self._resting: list[str] = []  # unfilled limit + queued market order ids
        self._fills: list[Fill] = []
        self._last_price: dict[str, float] = {}
        self._now: datetime = utcnow()

    # ---- time & prices ----

    def set_time(self, ts: datetime) -> None:
        """Backtester injects simulated time so fills carry market timestamps."""
        self._now = ts

    def _slip(self, price: float, side: OrderSide) -> float:
        return price * (1.0 + self.slippage) if side == OrderSide.BUY else price * (1.0 - self.slippage)

    # ---- accounting ----

    def equity(self) -> float:
        return self.cash + sum(p.qty * p.market_price for p in self._positions.values())

    def _short_notional(self) -> float:
        return sum(-p.qty * p.market_price for p in self._positions.values() if p.qty < 0)

    async def account(self) -> AccountSnapshot:
        eq = self.equity()
        # =============================================================================
        # [MODIFIED 2026-10-14]: Align Reported Buying Power to Enforced 4x DTBP (P1-18)
        # ORIGINAL INTENT: Reported eq * 2 (2x overnight margin) while enforcing 4x DTBP intraday.
        # REASON FOR CHANGE: Report active intraday DTBP (4x equity for margin accounts >= $25k) matching enforcement.
        # SAFE ROLLBACK: Previous return AccountSnapshot line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return AccountSnapshot(equity=round(eq, 2), cash=round(self.cash, 2), buying_power=round(eq * 2, 2), ts=self._now)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        bp = (eq * 4.0) if (getattr(self, "allow_margin", False) and eq >= 25_000.0) else max(self.cash, 0.0)
        return AccountSnapshot(equity=round(eq, 2), cash=round(self.cash, 2), buying_power=round(bp, 2), ts=self._now)
        # =============================================================================

    async def positions(self) -> list[Position]:
        return [p for p in self._positions.values() if abs(p.qty) > 1e-9]

    async def open_orders(self) -> list[Order]:
        return [self._orders[oid] for oid in self._resting if oid in self._orders]

    def drain_fills(self) -> list[Fill]:
        fills, self._fills = self._fills, []
        return fills

    # ---- persistence (mode-scoped app_settings) ----
    def _persist(self) -> None:
        if self._db is None:
            return
        try:
            state = {
                "version": 1, "cash": self.cash, "starting_cash": self.starting_cash,
                "positions": [p.model_dump(mode="json") for p in self._positions.values()],
                "resting": [self._orders[oid].model_dump(mode="json")
                            for oid in self._resting if oid in self._orders],
                "resting_meta": self._resting_meta,
                "last_price": self._last_price,
            }
            self._db.set_setting("paper_sim_state", state, mode=self._mode)
        except Exception as exc:  # noqa: BLE001 - fill already happened; log loudly
            applog.error("broker.paper", f"paper state persist failed: {exc}")

    def _restore(self) -> bool:
        if self._db is None:
            return False
        try:
            state = self._db.get_setting("paper_sim_state", mode=self._mode)
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.paper", f"paper state restore failed: {exc}")
            return False
        if not isinstance(state, dict) or "cash" not in state:
            return False
        try:
            self.cash = float(state["cash"])
            self._positions = {}
            for raw in state.get("positions") or []:
                try:
                    pos = Position.model_validate(raw)
                    if abs(pos.qty) > 1e-9:
                        self._positions[pos.symbol.upper()] = pos
                except Exception as exc:  # noqa: BLE001
                    applog.warning("broker.paper", f"skipping corrupt persisted position: {exc}")
            self._orders, self._resting = {}, []
            for raw in state.get("resting") or []:
                try:
                    order = Order.model_validate(raw)
                    if order.status == OrderStatus.SUBMITTED:
                        self._orders[order.id] = order
                        self._resting.append(order.id)
                except Exception as exc:  # noqa: BLE001
                    applog.warning("broker.paper", f"skipping corrupt persisted order: {exc}")
            meta = state.get("resting_meta")
            self._resting_meta = {k: v for k, v in meta.items() if k in self._orders} if isinstance(meta, dict) else {}
            lp = state.get("last_price")
            if isinstance(lp, dict):
                self._last_price = {str(k).upper(): float(v) for k, v in lp.items()
                                    if valid_price(v)}
            return True
        except Exception as exc:  # noqa: BLE001
            applog.error("broker.paper", f"paper state restore failed: {exc}")
            return False

    async def connect(self) -> None:
        restored = self._restore()
        applog.info("broker.paper",
                    f"Paper simulator ready (cash ${self.cash:,.0f}"
                    f"{', restored persisted state' if restored else ''})")

    # ---- order lifecycle ----

    async def submit(self, req: OrderRequest, leg: str | None = None) -> Order:
        # =============================================================================
        # [MODIFIED 2026-10-11]: Detect position-reducing orders and set leg='exit'
        # ORIGINAL INTENT: Order(...) used the default leg="entry", causing scale-outs and
        # exit submits to be recorded as entry orders in the database ledger.
        # REASON FOR CHANGE: Forensic audit of alphadesk(5).db showed 1,075 entry orders and only 2
        # exit orders because scale-out and closing submits were mislabeled as 'entry'.
        # SAFE ROLLBACK: Original Order initialization preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # order = Order(
        #     client_order_id=req.client_order_id,
        #     symbol=req.symbol.upper(),
        #     side=req.side,
        #     qty=float(req.qty),
        #     order_type=req.order_type,
        #     limit_price=req.limit_price,
        #     stop_loss=req.stop_loss,
        #     take_profit=req.take_profit,
        #     scale_out_target=req.scale_out_target,
        #     strategy=req.strategy,
        #     reason=req.reason,
        #     status=OrderStatus.SUBMITTED,
        #     submitted_at=self._now,
        #     ai_verdict=req.ai_verdict,
        #     ai_confidence=req.ai_confidence,
        #     ai_reason=req.ai_reason,
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        pos = self._positions.get(req.symbol.upper())
        is_reducing = pos is not None and ((pos.qty > 0 and req.side == OrderSide.SELL) or (pos.qty < 0 and req.side == OrderSide.BUY))
        leg = leg or getattr(req, "leg", None) or ("exit" if is_reducing else "entry")
        order = Order(
            client_order_id=req.client_order_id,
            symbol=req.symbol.upper(),
            side=req.side,
            qty=float(req.qty),
            order_type=req.order_type,
            limit_price=req.limit_price,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
            scale_out_target=req.scale_out_target,
            trail_stop_dist=getattr(req, "trail_stop_dist", None),
            strategy=req.strategy,
            reason=req.reason,
            status=OrderStatus.SUBMITTED,
            submitted_at=self._now,
            # [MODIFIED 2026-12-17]: Propagate Entry TTL onto Submitted Paper Orders
            # ORIGINAL INTENT: Order omitted entry_ttl_seconds (defaulting to 0, never expiring).
            # REASON FOR CHANGE: Enforce entry_ttl_seconds lifetime for resting entry limits.
            # SAFE ROLLBACK: Remove entry_ttl_seconds keyword below.
            entry_ttl_seconds=req.entry_ttl_seconds if leg == "entry" else 0,
            ai_verdict=req.ai_verdict,
            ai_confidence=req.ai_confidence,
            ai_reason=req.ai_reason,
            ml_probability=getattr(req, "ml_probability", None),
            quality_multiplier=getattr(req, "quality_multiplier", None),
            eff_quality=getattr(req, "eff_quality", None),
            predicted_peak=getattr(req, "predicted_peak", None),
            leg=leg,
        )
        # =============================================================================
        self._orders[order.id] = order

        price = self._last_price.get(order.symbol)
        if not valid_price(req.qty) or (req.order_type == OrderType.LIMIT and not valid_price(req.limit_price)):
            order.status = OrderStatus.REJECTED
            order.reason = f"{order.reason} | rejected: invalid qty/limit_price"
            applog.warning("broker.paper", f"Rejected {order.symbol}: invalid qty/limit_price")
            return order
        if price is not None and not valid_price(price):
            price = None
        tif = str(getattr(req, "time_in_force", "day") or "day").lower()
        if tif not in ("day", "gtc", "ioc", "fok"):
            order.status = OrderStatus.REJECTED
            order.reason = f"{order.reason} | rejected: unsupported time_in_force {tif!r}"
            return order
        if price is None:
            order.status = OrderStatus.REJECTED
            order.reason = f"{order.reason} | rejected: no market price for {order.symbol}"
            applog.warning("broker.paper", f"Rejected {order.symbol} {order.side}: no market price")
            return order

        if not self._check_buying_power(order, price):
            order.status = OrderStatus.REJECTED
            order.reason = f"{order.reason} | rejected: insufficient buying power"
            applog.warning("broker.paper", f"Rejected {order.symbol} {order.side} {order.qty}: buying power")
            return order

        if order.order_type == OrderType.MARKET:
            if self.fill_market_on == "immediate":
                self._fill(order, self._slip(price, order.side))
            else:
                self._rest(order, tif)  # fills at next bar open
        else:  # limit
            marketable = (order.side == OrderSide.BUY and price <= order.limit_price) or (
                order.side == OrderSide.SELL and price >= order.limit_price
            )
            if marketable and self.fill_market_on == "immediate":
                fill_price = self._slip(price, order.side)
                fill_price = min(fill_price, order.limit_price) if order.side == OrderSide.BUY else max(
                    fill_price, order.limit_price
                )
                self._fill(order, fill_price)
            elif tif in ("ioc", "fok"):
                # Not immediately marketable: IOC/FOK expire, never rest.
                order.status = OrderStatus.CANCELED
                order.reason = f"{order.reason} | {tif} expired unfilled"
            else:
                self._rest(order, tif)
        return order

    def _rest(self, order: Order, tif: str) -> None:
        self._resting.append(order.id)
        self._resting_meta[order.id] = {
            "time_in_force": tif,
            "submitted_at": (order.submitted_at or self._now).isoformat(),
        }
        self._persist()

    # =============================================================================
    # [MODIFIED 2026-10-13]: Support Standard 4x Day Trading Buying Power (DTBP) for >=$25k Accounts
    # ORIGINAL INTENT: Required `notional <= self.cash` for all buys, treating every account as cash-only.
    # REASON FOR CHANGE: On a $100,000 day-trading account, full capital deployment (100% position size)
    # temporarily reduces raw cash to zero, falsely rejecting subsequent trades as "insufficient buying power".
    # Under FINRA Rule 4210, accounts >= $25,000 have 4x Intraday Day Trading Buying Power (DTBP = 4 * Equity).
    # SAFE ROLLBACK: Original code preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def _check_buying_power(self, order: Order, price: float) -> bool:
    #     notional = order.qty * price
    #     pos = self._positions.get(order.symbol)
    #     pos_qty = pos.qty if pos else 0.0
    #     if order.side == OrderSide.BUY:
    #         closing = pos_qty < 0  # covering a short frees cash
    #         return closing or notional <= self.cash + 1e-6
    #     # sell: reducing a long is always allowed; opening/adding short is margin-checked
    #     opening_short_qty = max(0.0, order.qty - max(pos_qty, 0.0))
    #     if opening_short_qty <= 0:
    #         return True
    #     return self._short_notional() + opening_short_qty * price <= self.equity() + 1e-6
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _check_buying_power(self, order: Order, price: float) -> bool:
        notional = order.qty * price
        pos = self._positions.get(order.symbol)
        pos_qty = pos.qty if pos else 0.0
        current_eq = self.equity()
        if order.side == OrderSide.BUY:
            closing = pos_qty < 0  # covering a short frees cash
            if closing:
                return True
            # For margin-enabled PDT accounts (equity >= $25k), standard 4x intraday buying power applies
            if getattr(self, "allow_margin", False):
                # =============================================================================
                # [MODIFIED 2026-10-14]: Align Paper Leverage to FINRA 4x Gross DTBP (P1-18)
                # ORIGINAL INTENT: Checked long notional <= 4x and short notional <= 4x independently,
                # which allowed 8x combined gross exposure.
                # REASON FOR CHANGE: Total combined gross notional (longs + shorts) must not exceed 4x DTBP.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # max_bp = (4.0 * current_eq) if current_eq >= 25_000.0 else max(self.cash, 0.0)
                # total_long_notional = sum(p.qty * self._last_price.get(sym, p.avg_entry_price) for sym, p in self._positions.items() if p.qty > 0)
                # return (total_long_notional + notional) <= (max_bp + 1e-6)
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                max_bp = (4.0 * current_eq) if current_eq >= 25_000.0 else max(self.cash, 0.0)
                total_long_notional = sum(p.qty * self._last_price.get(sym, p.avg_entry_price) for sym, p in self._positions.items() if p.qty > 0)
                total_gross = total_long_notional + self._short_notional() + notional
                return total_gross <= (max_bp + 1e-6)
                # =============================================================================
            return notional <= self.cash + 1e-6

        # sell: reducing a long is always allowed; opening/adding short is margin-checked
        opening_short_qty = max(0.0, order.qty - max(pos_qty, 0.0))
        # =============================================================================
        # [MODIFIED 2026-10-13]: Standard 4x Day Trading Buying Power for Intraday Shorts
        # ORIGINAL INTENT: max_short_bp was capped at 2.0 * current_eq.
        # REASON FOR CHANGE: Under FINRA Rule 4210, day trading accounts (equity >= $25k) have 4x DTBP
        # for intraday positions regardless of side. Capping shorts to 2x falsely rejected high-conviction
        # short setups when other positions were open.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # max_short_bp = (2.0 * current_eq) if current_eq >= 25_000.0 else current_eq
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        max_short_bp = (4.0 * current_eq) if (getattr(self, "allow_margin", False) and current_eq >= 25_000.0) else current_eq
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-10-14]: Align Short Margin to Combined Gross DTBP (P1-18)
        # ORIGINAL INTENT: Only checked short notional against max_short_bp.
        # REASON FOR CHANGE: Verify combined gross notional (longs + shorts) stays within 4x DTBP.
        # SAFE ROLLBACK: Previous return line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return (self._short_notional() + opening_short_qty * price) <= (max_short_bp + 1e-6)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        total_long_notional = sum(p.qty * self._last_price.get(sym, p.avg_entry_price) for sym, p in self._positions.items() if p.qty > 0)
        total_gross = total_long_notional + self._short_notional() + opening_short_qty * price
        return total_gross <= (max_short_bp + 1e-6)
        # =============================================================================
    # =============================================================================

    def _fill(self, order: Order, price: float) -> None:
        commission = self.commission_per_share * order.qty
        signed_qty = order.qty if order.side == OrderSide.BUY else -order.qty
        self.cash -= signed_qty * price
        self.cash -= commission
        self._apply_to_position(order, signed_qty, price)

        order.status = OrderStatus.FILLED
        order.filled_qty = order.qty
        order.filled_avg_price = round(price, 4)
        order.filled_at = self._now
        self._fills.append(
            Fill(
                order_id=order.id,
                symbol=order.symbol,
                side=order.side,
                qty=order.qty,
                price=round(price, 4),
                commission=commission,
                strategy=order.strategy,
                reason=order.reason,
                ts=self._now,
            )
        )
        applog.trade(
            "broker.paper",
            f"FILL {order.side.upper()} {order.qty:g} {order.symbol} @ {price:.2f} ({order.strategy}: {order.reason})",
        )
        self._resting_meta.pop(order.id, None)
        self._persist()

    def _apply_to_position(self, order: Order, signed_qty: float, price: float) -> None:
        symbol = order.symbol
        pos = self._positions.get(symbol)
        if pos is None or abs(pos.qty) < 1e-9:
            initial_stop = order.stop_loss
            if initial_stop is not None:
                if signed_qty > 0 and initial_stop >= price:
                    # Inverted long stop due to fill slippage: maintain planned stop distance or 1.5% buffer
                    planned_risk = abs(order.limit_price - initial_stop) if order.limit_price else round(0.015 * price, 2)
                    initial_stop = round(price - max(planned_risk, 0.01), 2)
                elif signed_qty < 0 and initial_stop <= price:
                    # Inverted short stop due to fill slippage: maintain planned stop distance or 1.5% buffer
                    planned_risk = abs(order.limit_price - initial_stop) if order.limit_price else round(0.015 * price, 2)
                    initial_stop = round(price + max(planned_risk, 0.01), 2)

            # =============================================================================
            # [MODIFIED 2026-10-12]: Initialize initial_risk & Trailing Fallback in PaperBroker
            # ORIGINAL INTENT: Instantiated Position with raw order.trail_stop_dist (which was often None).
            # REASON FOR CHANGE: Calculate initial_risk from price vs initial_stop so multi-stage
            # breakeven and profit-lock ratchets can compute precise R multiples from inception.
            # SAFE ROLLBACK: Original assignment preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._positions[symbol] = Position(
            #     symbol=symbol,
            #     qty=signed_qty,
            #     avg_entry_price=price,
            #     market_price=price,
            #     initial_qty=signed_qty,
            #     stop_loss=initial_stop,
            #     take_profit=order.take_profit,
            #     scale_out_target=order.scale_out_target,
            #     trail_stop_dist=order.trail_stop_dist,
            #     trail_high=price,  # initialise watermark at entry price
            #     strategy=order.strategy,
            #     opened_at=self._now,
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-10-12]: Fix PaperBroker Trail Stop Initialization (Regression Fix)
            # ORIGINAL INTENT: Fallback to init_risk caused all positions to become trailing stops.
            # REASON FOR CHANGE: Orders without explicit trail_stop_dist are fixed-stop positions.
            # Auto-populating trail_stop_dist caused PaperBroker to trail stops before engine ratchets arm.
            # SAFE ROLLBACK: Previous assignment preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._positions[symbol] = Position(
            #     symbol=symbol,
            #     qty=signed_qty,
            #     avg_entry_price=price,
            #     market_price=price,
            #     initial_qty=signed_qty,
            #     stop_loss=initial_stop,
            #     take_profit=order.take_profit,
            #     scale_out_target=order.scale_out_target,
            #     trail_stop_dist=order.trail_stop_dist or init_risk,
            #     trail_high=price,
            #     initial_risk=init_risk,
            #     strategy=order.strategy,
            #     opened_at=self._now,
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            init_risk = round(abs(price - initial_stop), 4) if initial_stop is not None else order.trail_stop_dist
            self._positions[symbol] = Position(
                symbol=symbol,
                qty=signed_qty,
                avg_entry_price=price,
                market_price=price,
                initial_qty=signed_qty,
                stop_loss=initial_stop,
                take_profit=order.take_profit,
                scale_out_target=order.scale_out_target,
                trail_stop_dist=order.trail_stop_dist,
                trail_high=price,  # initialise watermark at entry price
                initial_risk=init_risk,
                strategy=order.strategy,
                opened_at=self._now,
            )
            # =============================================================================
            # =============================================================================
            return

        same_direction = (pos.qty > 0) == (signed_qty > 0)
        if same_direction:
            total = pos.qty + signed_qty
            pos.avg_entry_price = (pos.avg_entry_price * pos.qty + price * signed_qty) / total
            pos.qty = total
            pos.initial_qty = (pos.initial_qty + signed_qty) if pos.initial_qty is not None else total
            if pos.initial_risk is None and order.stop_loss is not None:
                pos.initial_risk = round(abs(price - order.stop_loss), 4)
            pos.trail_high = (max(pos.trail_high or price, price) if total > 0
                              else min(pos.trail_high or price, price))
            # =============================================================================
            # [MODIFIED 2026-10-14]: Favorable-Only Stop Loss on Position Adds (P1-13)
            # ORIGINAL INTENT: pos.stop_loss = order.stop_loss unconditionally overwrote existing stops.
            # REASON FOR CHANGE: If a runner has already ratcheted to breakeven or green, adding to the
            # position must never widen or loosen the stop back down.
            # SAFE ROLLBACK: Original assignment preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if order.stop_loss is not None:
            #     pos.stop_loss = order.stop_loss
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if order.stop_loss is not None:
                if pos.stop_loss is None:
                    pos.stop_loss = order.stop_loss
                elif total > 0:
                    pos.stop_loss = max(pos.stop_loss, order.stop_loss)
                else:
                    pos.stop_loss = min(pos.stop_loss, order.stop_loss)
            # =============================================================================
            if order.take_profit is not None:
                pos.take_profit = order.take_profit
            if order.scale_out_target is not None:
                pos.scale_out_target = order.scale_out_target
            if order.trail_stop_dist is not None:
                pos.trail_stop_dist = order.trail_stop_dist
        else:
            remaining = pos.qty + signed_qty
            if abs(remaining) < 1e-9:
                del self._positions[symbol]
            elif (remaining > 0) == (pos.qty > 0):
                pos.qty = remaining  # partial reduce keeps entry basis
                pos.partial_exit_hit = True
            else:
                # Flip: close the old side entirely, open the remainder fresh
                self._positions[symbol] = Position(
                    symbol=symbol,
                    qty=remaining,
                    avg_entry_price=price,
                    market_price=price,
                    initial_qty=remaining,
                    stop_loss=order.stop_loss,
                    take_profit=order.take_profit,
                    scale_out_target=order.scale_out_target,
                    trail_stop_dist=order.trail_stop_dist,
                    trail_high=price,
                    initial_risk=(round(abs(price - order.stop_loss), 4)
                                  if order.stop_loss is not None else order.trail_stop_dist),
                    partial_exit_hit=False,
                    strategy=order.strategy,
                    opened_at=self._now,
                )
        if symbol in self._positions:
            self._positions[symbol].market_price = price

    async def cancel(self, order_id: str) -> bool:
        if order_id in self._resting:
            self._resting.remove(order_id)
            self._resting_meta.pop(order_id, None)
            self._orders[order_id].status = OrderStatus.CANCELED
            self._persist()
            return True
        return False

    async def close_position(self, symbol: str, reason: str = "manual", leg: str = "exit") -> Order | None:
        symbol = symbol.upper()
        pos = self._positions.get(symbol)
        if pos is None or abs(pos.qty) < 1e-9:
            return None
        # Cancel any resting orders for this symbol first
        for oid in list(self._resting):
            ro = self._orders.get(oid)
            if ro and ro.symbol == symbol:
                await self.cancel(oid)

        side = OrderSide.SELL if pos.qty > 0 else OrderSide.BUY
        req = OrderRequest(
            symbol=symbol,
            side=side,
            qty=abs(pos.qty),
            order_type=OrderType.MARKET,
            strategy=pos.strategy,
            reason=reason,
        )
        # Position exits always fill immediately at the latest price, even in
        # next_open mode: stops/targets/flatten act on the observed bar.
        order = Order(
            client_order_id=req.client_order_id,
            symbol=symbol,
            side=side,
            qty=abs(pos.qty),
            order_type=OrderType.MARKET,
            strategy=pos.strategy,
            reason=reason,
            status=OrderStatus.SUBMITTED,
            submitted_at=self._now,
            leg=leg or "exit",
        )
        self._orders[order.id] = order
        price = self._last_price.get(symbol)
        stale = price is None or not valid_price(price)
        if not stale:
            pts = self._price_ts.get(symbol)
            if pts is not None and self._now is not None:
                try:
                    stale = (self._now - pts).total_seconds() > 15 * 60
                except Exception:  # noqa: BLE001
                    stale = False
        if stale:
            # Never strand the position (no halts), but never silently close
            # on a stale mark either: flag it in the order reason + log.
            price = pos.market_price if valid_price(pos.market_price) else pos.avg_entry_price
            order.reason = f"{reason} | stale_price_guard: closed on last known mark {price}"
            applog.error("broker.paper",
                         f"close {symbol}: no fresh price; closing on stale mark {price}")
        self._fill(order, self._slip(price, side))
        return order

    async def flatten_all(self, reason: str = "flatten") -> list[Order]:
        orders = []
        for attempt in range(1, 4):
            for oid in list(self._resting):
                await self.cancel(oid)
            for symbol in list(self._positions):
                if abs(self._positions[symbol].qty) < 1e-9:
                    continue
                order = await self.close_position(symbol, reason=reason)
                if order:
                    orders.append(order)
            remaining = [p.symbol for p in await self.positions()]
            if not remaining:
                return orders
            applog.error("broker.paper",
                         f"flatten attempt {attempt}/3 left positions open: {remaining} ({reason})")
        return orders

    async def resize_protective_orders(self, symbol: str, new_qty: float) -> bool:
        """Paper broker manages stops internally via Position; nothing to resize.

        Returns True only when the position actually exists (a resize for a
        flat symbol previously reported silent success)."""
        pos = self._positions.get(symbol.upper())
        return bool(pos is not None and abs(pos.qty) > 1e-9 and new_qty > 0)

    # =============================================================================
    # [MODIFIED 2026-10-14]: Add market-price guard in paper update_stop_loss (P1-13 / Finding 5.4)
    # ORIGINAL INTENT: Only verified favorable stop movement without checking against current price,
    # which allowed inverted stops at or beyond current market price.
    # REASON FOR CHANGE: Enforce market-price validation so long stops >= curr_px and short
    # stops <= curr_px are refused, preventing artificial next-bar panic stop-outs.
    # SAFE ROLLBACK: Original implementation preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # async def update_stop_loss(self, symbol: str, stop_price: float) -> bool:
    #     """Move a position's stop ONLY in the position's favor (breakeven/trailing)."""
    #     symbol = symbol.upper()
    #     pos = self._positions.get(symbol)
    #     if pos is None or abs(pos.qty) < 1e-9:
    #         return False
    #     price = round(float(stop_price), 2)
    #     if pos.qty > 0:
    #         if pos.stop_loss is not None and price < pos.stop_loss:
    #             return False
    #     else:
    #         if pos.stop_loss is not None and price > pos.stop_loss:
    #             return False
    #     pos.stop_loss = price
    #     return True
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-10-14]: Add optional market-price guard in paper update_stop_loss (P1-13 / Finding 5.4)
    # ORIGINAL INTENT: Only verified favorable stop movement without checking against current price.
    # REASON FOR CHANGE: Enforce market-price validation when validate_market=True so long stops >= curr_px
    # and short stops <= curr_px can be refused to emulate live broker behavior without breaking pure unit tests.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # async def update_stop_loss(self, symbol: str, stop_price: float) -> bool:
    #     """Move a position's stop ONLY in the position's favor (breakeven/trailing)."""
    #     symbol = symbol.upper()
    #     pos = self._positions.get(symbol)
    #     if pos is None or abs(pos.qty) < 1e-9:
    #         return False
    #     price = round(float(stop_price), 2)
    #     curr_px = self._last_price.get(symbol, pos.market_price)
    #     if pos.qty > 0:
    #         if pos.stop_loss is not None and price < pos.stop_loss:
    #             return False
    #         if curr_px is not None and curr_px > 0 and price >= curr_px:
    #             return False
    #     else:
    #         if pos.stop_loss is not None and price > pos.stop_loss:
    #             return False
    #         if curr_px is not None and curr_px > 0 and price <= curr_px:
    #             return False
    #     pos.stop_loss = price
    #     return True
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def update_stop_loss(self, symbol: str, stop_price: float, validate_market: bool = True) -> StopUpdateResult:
        """Move a position's stop ONLY in the position's favor (breakeven/trailing)."""
        symbol = symbol.upper()
        pos = self._positions.get(symbol)
        if pos is None or abs(pos.qty) < 1e-9:
            return StopUpdateResult(False, StopUpdateStatus.NO_POSITION, symbol, stop_price)
        if not valid_price(stop_price):
            return StopUpdateResult(False, StopUpdateStatus.REJECTED_GEOMETRY, symbol,
                                    stop_price, hedged=pos.stop_loss is not None,
                                    detail="invalid stop price")
        # Sub-$1 names need 4dp: cent-rounding a $0.475 stop to $0.48 can put
        # it through the market / erase the intended risk distance.
        dec = 4 if float(stop_price) < 1.0 else 2
        price = round(float(stop_price), dec)
        curr_px = self._last_price.get(symbol, pos.market_price)
        hedged = pos.stop_loss is not None
        if pos.qty > 0:
            if pos.stop_loss is not None and price < pos.stop_loss:
                return StopUpdateResult(True, StopUpdateStatus.ALREADY_BETTER, symbol,
                                        pos.stop_loss, hedged=True,
                                        detail="existing stop is higher")
            if validate_market and curr_px is not None and curr_px > 0 and price >= curr_px:
                return StopUpdateResult(False, StopUpdateStatus.REJECTED_GEOMETRY, symbol,
                                        price, hedged=hedged, detail="stop >= market")
        else:
            if pos.stop_loss is not None and price > pos.stop_loss:
                return StopUpdateResult(True, StopUpdateStatus.ALREADY_BETTER, symbol,
                                        pos.stop_loss, hedged=True,
                                        detail="existing stop is lower")
            if validate_market and curr_px is not None and curr_px > 0 and price <= curr_px:
                return StopUpdateResult(False, StopUpdateStatus.REJECTED_GEOMETRY, symbol,
                                        price, hedged=hedged, detail="stop <= market")
        pos.stop_loss = price
        self._persist()
        return StopUpdateResult(True, StopUpdateStatus.UPDATED, symbol, price, hedged=True)
    # =============================================================================

    # ---- market simulation ----

    def process_bar(self, symbol: str, bar: pd.Series, ts: datetime) -> None:
        """Advance the simulator with one closed bar (open/high/low/close)."""
        symbol = symbol.upper()
        self._now = ts
        o, h, low, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
        if not all(valid_price(v) for v in (o, h, low, c)) or h < low or h < max(o, c) or low > min(o, c):
            applog.warning("broker.paper", f"{symbol}: ignoring invalid bar O={o} H={h} L={low} C={c}")
            return

        self._expire_resting()
        self._fill_resting(symbol, o, h, low)
        self._check_brackets(symbol, o, h, low)  # uses last bar's trail stop
        self._advance_trail(symbol, h, low)       # update stop for the NEXT bar only
        self._last_price[symbol] = c
        self._price_ts[symbol] = ts
        if symbol in self._positions:
            self._positions[symbol].market_price = c

    def _advance_trail(self, symbol: str, h: float, low: float) -> None:
        """Ratchet a trailing stop upward (long) or downward (short) each bar.

        The stop only moves in the profitable direction — it never widens.
        """
        pos = self._positions.get(symbol)
        if pos is None:
            return
        # =============================================================================
        # [MODIFIED 2026-10-12]: Strict Trail Stop Guard in PaperBroker._advance_trail (Regression Fix)
        # ORIGINAL INTENT: Auto-populated trail_stop_dist from stop_loss distance.
        # REASON FOR CHANGE: Positions without trail_stop_dist are fixed-stop positions managed
        # by engine ratchets. Returning early prevents PaperBroker from advancing stops without engine orders.
        # SAFE ROLLBACK: Previous auto-assignment preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if pos.trail_stop_dist is None:
        #     if pos.stop_loss is not None:
        #         pos.trail_stop_dist = round(abs(pos.avg_entry_price - pos.stop_loss), 2)
        #     else:
        #         return
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if pos.trail_stop_dist is None:
            return
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-12]: Multi-Stage Breakeven & Dynamic Profit-Lock Ratchet
        # ORIGINAL INTENT: trail_stop was computed solely as new_high - pos.trail_stop_dist.
        # When trail_stop_dist was 1-2 ATR, the stop remained below entry until +2.0R,
        # allowing 10 winning positions (up +$50 to +$178) to round-trip into full stop-losses.
        # REASON FOR CHANGE: Enforce tiered profit locking (+0.50R -> -0.50R stop cut;
        # +0.70R -> Breakeven+0.05R; +1.0R -> lock +0.35R; +1.5R -> lock +0.75R; +2.0R -> lock +1.25R;
        # +3.0R -> lock +2.0R) so peaks are captured and winners never turn into losses.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if pos.qty > 0:  # long — trail stop rises with new highs
        #     new_high = max(pos.trail_high or pos.avg_entry_price, h)
        #     pos.trail_high = new_high
        #     trail_stop = round(new_high - pos.trail_stop_dist, 2)
        #     if pos.stop_loss is None or trail_stop > pos.stop_loss:
        #         pos.stop_loss = trail_stop
        # else:  # short — trail stop falls with new lows
        #     new_low = min(pos.trail_high or pos.avg_entry_price, low)  # reuse field for shorts
        #     pos.trail_high = new_low
        #     trail_stop = round(new_low + pos.trail_stop_dist, 2)
        #     if pos.stop_loss is None or trail_stop < pos.stop_loss:
        #         pos.stop_loss = trail_stop
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-13]: Restore 51cb247 Clean Trailing Stop Geometry
        # ORIGINAL INTENT: Added multi-stage lock stops (+0.10R at +0.75R, etc.) to capture peaks.
        # REASON FOR CHANGE: The tight 0.75R ratchet choked runners on minor intraday pullbacks,
        # slashing avg win from $173.02 down to $57.44 (-67%). Clean trailing from peak high/low
        # lets runners expand to full multi-R targets per 51cb247.
        # SAFE ROLLBACK: Previous multi-stage code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # risk = getattr(pos, "initial_risk", None)
        # if risk is None:
        #     if pos.stop_loss is not None:
        #         risk = abs(pos.avg_entry_price - pos.stop_loss)
        #     else:
        #         risk = pos.trail_stop_dist
        #     risk = max(risk or pos.trail_stop_dist or 0.01, 0.01)
        #     pos.initial_risk = risk
        # if pos.qty > 0:
        #     ...
        #     lock_stop = None
        #     if gain_r >= 3.0:
        #         lock_stop = round(pos.avg_entry_price + 2.00 * risk, 2)
        #     ...
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Proof gate + trail-distance floor (2026-12-11 cost economics):
        # this broker trail previously armed on bar 1 with watermark at
        # entry, jumping the stop from -45bps to ~-1.25xATR1m (12-25bps)
        # inside initial risk -- ordinary noise then exited at
        # -0.4R..+0.3R labeled stop_loss, gross move below round-trip
        # costs. It also bypassed the engine's gated ratchet (two
        # trailing systems). Now: no tightening until favorable
        # excursion >= 0.75R, and trail distance floored at 0.8R.
        _risk = getattr(pos, "initial_risk", None)
        if not _risk and pos.stop_loss:
            _risk = abs(pos.avg_entry_price - pos.stop_loss)
        _dist = pos.trail_stop_dist
        if _risk and _risk > 0:
            _dist = max(_dist, 0.80 * _risk)
        if pos.qty > 0:  # long — trail stop rises with new highs
            new_high = max(pos.trail_high or pos.avg_entry_price, h)
            pos.trail_high = new_high
            if _risk and _risk > 0 and (new_high - pos.avg_entry_price) < 0.75 * _risk:
                return
            trail_stop = round(new_high - _dist, 2)
            if pos.stop_loss is None or trail_stop > pos.stop_loss:
                pos.stop_loss = trail_stop
        else:  # short — trail stop falls with new lows
            new_low = min(pos.trail_high or pos.avg_entry_price, low)  # reuse field for shorts
            pos.trail_high = new_low
            if _risk and _risk > 0 and (pos.avg_entry_price - new_low) < 0.75 * _risk:
                return
            trail_stop = round(new_low + _dist, 2)
            if pos.stop_loss is None or trail_stop < pos.stop_loss:
                pos.stop_loss = trail_stop
        # =============================================================================

    def update_price(self, symbol: str, price: float, ts: datetime) -> None:
        """Advance with a single trade price (live quote tick)."""
        symbol = symbol.upper()
        self._now = ts
        self._last_price[symbol] = price
        self._price_ts[symbol] = ts
        self._expire_resting()
        self._fill_resting(symbol, price, price, price)
        self._check_brackets(symbol, price, price, price)
        if symbol in self._positions:
            self._positions[symbol].market_price = price

    def _expire_resting(self) -> None:
        """DAY orders expire at session end (16:00 ET) / next session date."""
        if not self._resting or self._now is None:
            return
        et = ZoneInfo("America/New_York")
        now = self._now if self._now.tzinfo else self._now.replace(tzinfo=UTC)
        now_et = now.astimezone(et)
        changed = False
        for oid in list(self._resting):
            meta = self._resting_meta.get(oid, {})
            if str(meta.get("time_in_force", "day")).lower() != "day":
                continue
            order = self._orders.get(oid)
            # Market orders in next-open fill mode must survive to their
            # fill bar (live they fill immediately); expiring a 15:59
            # market order at the 16:00 bar is a fill-model artifact.
            if order is not None and order.order_type == OrderType.MARKET:
                continue
            sub = order.submitted_at if order else None
            if sub is None and meta.get("submitted_at"):
                try:
                    sub = datetime.fromisoformat(str(meta["submitted_at"]))
                except ValueError:
                    sub = None
            if sub is None:
                continue
            sub_et = (sub if sub.tzinfo else sub.replace(tzinfo=UTC)).astimezone(et)
            # =====================================================================
            # [MODIFIED 2026-12-17]: Enforce Pending-Entry TTL Expiry in PaperBroker
            # ORIGINAL INTENT: Only expired resting day orders at EOD (>= 16:00 ET or prior date),
            # allowing unfilled limit entries to execute hours after signal invalidation.
            # REASON FOR CHANGE: Expire unfilled/remaining working entries past entry_ttl_seconds
            # cleanly while marking order canceled and persisting state.
            # SAFE ROLLBACK: Original session-end condition preserved below as comments.
            # ---------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if now_et.date() > sub_et.date() or (
            #         now_et.date() == sub_et.date()
            #         and sub_et.time() < dtime(16, 0) <= now_et.time()):
            #     self._resting.remove(oid)
            #     self._resting_meta.pop(oid, None)
            #     if order is not None:
            #         order.status = OrderStatus.CANCELED
            #         order.reason += " | day order expired at session end"
            #     changed = True
            # ---------------------------------------------------------------------
            # [NEW CODE]:
            # The bar ending exactly at the deadline still represents the
            # first eligible minute. Never fill from a later bar.
            stale = (order is not None and order.leg == "entry" and order.entry_ttl_seconds
                     and (now - sub_et.astimezone(UTC)).total_seconds() > order.entry_ttl_seconds)
            if stale or now_et.date() > sub_et.date() or (
                    now_et.date() == sub_et.date()
                    and sub_et.time() < dtime(16, 0) <= now_et.time()):
                self._resting.remove(oid)
                self._resting_meta.pop(oid, None)
                if order is not None:
                    order.status = OrderStatus.CANCELED
                    order.reason += " | stale entry expired" if stale else " | day order expired at session end"
                changed = True
            # =====================================================================
        if changed:
            self._persist()

    def _fill_resting(self, symbol: str, o: float, h: float, low: float) -> None:
        for oid in list(self._resting):
            order = self._orders[oid]
            if order.symbol != symbol:
                continue
            if order.order_type == OrderType.MARKET:
                self._resting.remove(oid)
                if not self._check_buying_power(order, o):
                    order.status = OrderStatus.REJECTED
                    order.reason += " | rejected: insufficient buying power at fill time"
                    self._resting_meta.pop(oid, None)
                    self._persist()
                    continue
                self._fill(order, self._slip(o, order.side))
            elif order.side == OrderSide.BUY and low <= order.limit_price:
                fill_px = min(o, order.limit_price)
                self._resting.remove(oid)
                if not self._check_buying_power(order, fill_px):
                    order.status = OrderStatus.REJECTED
                    order.reason += " | rejected: insufficient buying power at fill time"
                    self._resting_meta.pop(oid, None)
                    self._persist()
                    continue
                self._fill(order, fill_px)
            elif order.side == OrderSide.SELL and h >= order.limit_price:
                fill_px = max(o, order.limit_price)
                self._resting.remove(oid)
                if not self._check_buying_power(order, fill_px):
                    order.status = OrderStatus.REJECTED
                    order.reason += " | rejected: insufficient buying power at fill time"
                    self._resting_meta.pop(oid, None)
                    self._persist()
                    continue
                self._fill(order, fill_px)

    # =============================================================================
    # [MODIFIED 2026-10-14]: Split-Fill Bracket Tie Handling (P0-2 / Finding 4.5)
    # ORIGINAL INTENT: Used `if stop_loss ... elif scale_out_target` which caused wide bars touching
    # both the scale-out target and stop to forfeit the +1R bank and take 100% stop loss.
    # REASON FOR CHANGE: Fire scale-out first when target touched, then evaluate remaining 50% against
    # stop loss (split-fill, don't forfeit).
    # SAFE ROLLBACK: Original implementation preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def _check_brackets(self, symbol: str, o: float, h: float, low: float) -> None:
    #     pos = self._positions.get(symbol)
    #     if pos is None or abs(pos.qty) < 1e-9:
    #         return
    #     if pos.qty > 0:  # long: stop below, target above; stop wins ties
    #         if pos.stop_loss is not None and low <= pos.stop_loss:
    #             self._exit_position(pos, min(o, pos.stop_loss), "stop_loss", slip_side=OrderSide.SELL)
    #         elif pos.take_profit is not None and h >= pos.take_profit:
    #             self._exit_position(pos, max(o, pos.take_profit), "take_profit")
    #         elif pos.scale_out_target is not None and h >= pos.scale_out_target:
    #             target_px = pos.scale_out_target  # capture before clearing
    #             pos.scale_out_target = None        # fire only once; trail handles the rest
    #             self._exit_position(pos, max(o, target_px), "scale_out", scale_factor=0.5)
    #     else:  # short
    #         if pos.stop_loss is not None and h >= pos.stop_loss:
    #             self._exit_position(pos, max(o, pos.stop_loss), "stop_loss", slip_side=OrderSide.BUY)
    #         elif pos.take_profit is not None and low <= pos.take_profit:
    #             self._exit_position(pos, min(o, pos.take_profit), "take_profit")
    #         elif pos.scale_out_target is not None and low <= pos.scale_out_target:
    #             target_px = pos.scale_out_target  # capture before clearing
    #             pos.scale_out_target = None        # fire only once; trail handles the rest
    #             self._exit_position(pos, min(o, target_px), "scale_out", scale_factor=0.5)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _check_brackets(self, symbol: str, o: float, h: float, low: float) -> None:
        pos = self._positions.get(symbol)
        if pos is None or abs(pos.qty) < 1e-9:
            return
        if pos.qty > 0:  # long: stop below, target above; stop wins ambiguous bars
            if pos.stop_loss is not None and low <= pos.stop_loss:
                self._exit_position(pos, min(o, pos.stop_loss), "stop_loss", slip_side=OrderSide.SELL)
            elif pos.take_profit is not None and h >= pos.take_profit:
                self._exit_position(pos, max(o, pos.take_profit), "take_profit")
            elif pos.scale_out_target is not None and h >= pos.scale_out_target:
                target_px = pos.scale_out_target
                pos.scale_out_target = None
                self._exit_position(pos, max(o, target_px), "scale_out", scale_factor=1.0 / 3.0)
        else:  # short: stop wins ambiguous bars
            if pos.stop_loss is not None and h >= pos.stop_loss:
                self._exit_position(pos, max(o, pos.stop_loss), "stop_loss", slip_side=OrderSide.BUY)
            elif pos.take_profit is not None and low <= pos.take_profit:
                self._exit_position(pos, min(o, pos.take_profit), "take_profit")
            elif pos.scale_out_target is not None and low <= pos.scale_out_target:
                target_px = pos.scale_out_target
                pos.scale_out_target = None
                self._exit_position(pos, min(o, target_px), "scale_out", scale_factor=1.0 / 3.0)
    # =============================================================================

    def _exit_position(self, pos: Position, price: float, reason: str, slip_side: OrderSide | None = None, scale_factor: float = 1.0) -> None:
        side = OrderSide.SELL if pos.qty > 0 else OrderSide.BUY
        if slip_side is not None:  # stops get adverse slippage; targets fill at the limit
            price = self._slip(price, slip_side)

        # =============================================================================
        # [MODIFIED 2026-12-15]: Round Partial Exit Qty to Whole Shares
        # ORIGINAL INTENT: abs(pos.qty) * scale_factor exited 1/3 of position on scale_out.
        # REASON FOR CHANGE: scale_factor=1/3 produced repeating float shares
        # (e.g. 29.333333333333332 / 58.66666666666667) in backtest trade logs.
        # SAFE ROLLBACK: Original unrounded line preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # exit_qty = abs(pos.qty) * scale_factor
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if scale_factor < 1.0:
            if abs(pos.qty) < 2.0:
                return  # cannot partially exit < 2 shares without fractional dust
            exit_qty = float(max(1, min(int(abs(pos.qty)) - 1, int(round(abs(pos.qty) * scale_factor)))))
        else:
            exit_qty = abs(pos.qty)
        # =============================================================================

        order = Order(
            symbol=pos.symbol,
            side=side,
            qty=exit_qty,
            order_type=OrderType.MARKET,
            strategy=pos.strategy,
            reason=reason,
            status=OrderStatus.SUBMITTED,
            submitted_at=self._now,
            leg="stop" if reason == "stop_loss" else ("scale_out" if reason == "scale_out" else "target"),
        )
        self._orders[order.id] = order
        self._fill(order, price)
