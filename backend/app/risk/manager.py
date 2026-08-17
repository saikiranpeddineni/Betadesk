"""Risk manager -- every order passes through here before reaching a broker.

Capital preservation rules, in evaluation order:

1. kill switches: hard halt (max drawdown) and daily halt (max daily loss)
2. loss-streak cooldown (global, per-strategy, per-symbol)
3. session windows: entries blocked near the close; flatten window enforced
4. exposure: max open positions, one position per symbol, per-position cap
5. pending order dedup: block if order already in-flight for this symbol
6. instrument quality: minimum price and liquidity
7. PDT protection for small live accounts (rolling 5-day window)
8. stop/take-profit geometry validation
9. ATR/stop-based position sizing -- risk a fixed % of equity per trade
10. Optional limit order support (entry_order_type = "limit")
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from app.config import RiskConfig
from app.core.clock import MarketClock
from app.core.domain import (
    Order,
    OrderRequest,
    OrderSide,
    OrderType,
    Position,
    Signal,
    SignalAction,
    TradeRecord,
)
from app.core.logging import applog

PDT_EQUITY_MIN = 25_000.0
PDT_MAX_DAY_TRADES = 3  # in any rolling 5-business-day window


def is_entry_order(order: Order, positions: list[Position]) -> bool:
    """Determine if a pending order is an entry (vs exit / stop / target).

    Used to count only true entry orders toward the max-open-positions cap.
    Differentiates entries from exits, stop-loss orders, take-profit orders,
    and position-reducing orders using the order side and position context.
    """
    if getattr(order, "leg", None) in ("stop", "target", "exit"):
        return False
    pos = next((p for p in positions if p.symbol.upper() == order.symbol.upper()), None)
    if pos is None:
        return True
    if pos.qty > 0 and order.side == OrderSide.SELL:
        return False
    if pos.qty < 0 and order.side == OrderSide.BUY:
        return False
    return True


@dataclass
class AccountContext:
    equity: float
    cash: float
    positions: list[Position]
    day_pnl: float
    session_start_equity: float
    peak_equity: float
    day_trades_today: int
    rolling_day_trades: int = 0          # rolling 5-day PDT window count
    is_paper: bool = False
    pending_entry_symbols: list[str] = field(default_factory=list)  # in-flight order symbols


@dataclass
class RiskDecision:
    approved: bool
    reason: str
    order: OrderRequest | None = None


class RiskManager:
    def __init__(self, config: RiskConfig, clock: MarketClock) -> None:
        self.config = config
        self.clock = clock
        self.hard_halted: bool = False
        self.hard_halt_reason: str = ""
        self.daily_halted: bool = False
        self.daily_halt_date: date | None = None
        self.consecutive_losses: int = 0
        self.cooldown_until: datetime | None = None
        # Per-strategy tracking
        self.strategy_consecutive_losses: dict[str, int] = {}
        self.strategy_cooldowns: dict[str, datetime] = {}
        # Per-symbol tracking
        self.symbol_cooldowns: dict[str, datetime] = {}
        self._pdt_warned = False
        self.de_risked_mode: bool = False

    # ---- risk state persistence (survives restarts) ----

    def get_risk_state(self) -> dict:
        """Return serializable snapshot of safety-critical risk state."""
        return {
            "consecutive_losses": self.consecutive_losses,
            "strategy_consecutive_losses": dict(self.strategy_consecutive_losses),
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "symbol_cooldowns": {sym: ts.isoformat() for sym, ts in self.symbol_cooldowns.items()},
            "strategy_cooldowns": {s: ts.isoformat() for s, ts in self.strategy_cooldowns.items()},
            "hard_halted": self.hard_halted,
            "hard_halt_reason": self.hard_halt_reason,
            "daily_halted": self.daily_halted,
            "daily_halt_date": self.daily_halt_date.isoformat() if self.daily_halt_date else None,
            "de_risked_mode": self.de_risked_mode,
        }

    def restore_risk_state(self, data: dict) -> None:
        """Restore safety-critical risk state from a durable checkpoint."""
        if not isinstance(data, dict):
            return
        self.consecutive_losses = data.get("consecutive_losses", 0)
        self.strategy_consecutive_losses = data.get("strategy_consecutive_losses", {})
        if data.get("cooldown_until"):
            try:
                self.cooldown_until = datetime.fromisoformat(data["cooldown_until"])
            except Exception:  # noqa: BLE001
                pass
        if data.get("symbol_cooldowns"):
            for sym, ts_str in data["symbol_cooldowns"].items():
                try:
                    self.symbol_cooldowns[sym] = datetime.fromisoformat(ts_str)
                except Exception:  # noqa: BLE001
                    pass
        if data.get("strategy_cooldowns"):
            for strat, ts_str in data["strategy_cooldowns"].items():
                try:
                    self.strategy_cooldowns[strat] = datetime.fromisoformat(ts_str)
                except Exception:  # noqa: BLE001
                    pass
        self.hard_halted = bool(data.get("hard_halted", False))
        self.hard_halt_reason = data.get("hard_halt_reason", "")
        self.daily_halted = data.get("daily_halted", False)
        if data.get("daily_halt_date"):
            try:
                self.daily_halt_date = date.fromisoformat(data["daily_halt_date"])
            except Exception:  # noqa: BLE001
                pass
        self.de_risked_mode = data.get("de_risked_mode", False)

    # ---- lifecycle hooks ----

    def on_trade_closed(self, trade: TradeRecord, now: datetime | None = None) -> None:
        strategy = trade.strategy or "manual"
        now_dt = now or datetime.now(UTC)

        if trade.pnl <= 0:
            symbol = trade.symbol.upper()
            # Per-symbol cooldown
            if self.config.symbol_cooldown_minutes > 0:
                self.symbol_cooldowns[symbol] = now_dt + timedelta(
                    minutes=self.config.symbol_cooldown_minutes
                )
                applog.warning(
                    "risk",
                    f"Loss on {symbol} -- cooling down this ticker for "
                    f"{self.config.symbol_cooldown_minutes} minutes",
                )
            # Global consecutive loss tracking
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.config.consecutive_loss_limit:
                self.cooldown_until = now_dt + timedelta(minutes=self.config.cooldown_minutes)
                applog.warning(
                    "risk",
                    f"{self.consecutive_losses} consecutive losses -- pausing new entries "
                    f"for {self.config.cooldown_minutes} minutes",
                )
            # Per-strategy consecutive loss tracking
            current_losses = self.strategy_consecutive_losses.get(strategy, 0) + 1
            self.strategy_consecutive_losses[strategy] = current_losses
            if current_losses >= self.config.strategy_consecutive_loss_limit:
                cooldown_time = now_dt + timedelta(minutes=self.config.strategy_cooldown_minutes)
                self.strategy_cooldowns[strategy] = cooldown_time
                applog.warning(
                    "risk",
                    f"Strategy '{strategy}' has {current_losses} consecutive losses -- "
                    f"pausing for {self.config.strategy_cooldown_minutes} minutes",
                )
        else:
            self.consecutive_losses = 0
            self.strategy_consecutive_losses[strategy] = 0
            # Clear expired strategy cooldowns
            now_dt2 = now_dt
            self.strategy_cooldowns = {k: v for k, v in self.strategy_cooldowns.items() if v > now_dt2}

    def roll_session(self, session_date) -> None:  # noqa: ANN001
        # A daily halt may only clear on a verified forward session transition.
        if self.daily_halted and self.daily_halt_date is not None and session_date > self.daily_halt_date:
            self.daily_halted = False
            self.daily_halt_date = None
            applog.info("risk", "New session -- daily loss halt cleared")
        self.cooldown_until = None
        self.consecutive_losses = 0
        self.strategy_consecutive_losses.clear()
        self.strategy_cooldowns.clear()
        self.symbol_cooldowns.clear()
        if self.de_risked_mode:
            self.de_risked_mode = False
            applog.info("risk", "New session -- profit sweep de-risking cleared, returning to 100% size")

    def reset_hard_halt(self) -> None:
        self.hard_halted = False
        self.hard_halt_reason = ""
        applog.warning("risk", "Hard halt manually reset -- trading re-enabled")

    # ---- halt checks (engine calls every tick) ----

    def check_halts(self, ctx: AccountContext, now: datetime | None = None) -> str | None:
        """Returns 'daily' or 'hard' when a halt newly trips this tick."""
        if not self.hard_halted and ctx.peak_equity > 0:
            dd_pct = (ctx.peak_equity - ctx.equity) / ctx.peak_equity * 100.0
            if dd_pct >= self.config.max_drawdown_pct:
                self.hard_halted = True
                self.hard_halt_reason = (
                    f"Max drawdown breached: {dd_pct:.1f}% >= {self.config.max_drawdown_pct}%"
                )
                applog.error("risk", f"KILL SWITCH: {self.hard_halt_reason}")
                return "hard"
        if not self.daily_halted and ctx.session_start_equity > 0:
            loss_pct = -ctx.day_pnl / ctx.session_start_equity * 100.0
            if loss_pct >= self.config.max_daily_loss_pct:
                self.daily_halted = True
                self.daily_halt_date = self.clock.session_date(now)
                applog.error(
                    "risk",
                    f"DAILY HALT: day loss {loss_pct:.2f}% >= {self.config.max_daily_loss_pct}% "
                    "-- flattening and stopping for the session",
                )
                return "daily"
        return None

    def in_cooldown(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        return self.cooldown_until is not None and now < self.cooldown_until

    def is_strategy_in_cooldown(self, strategy: str, now: datetime | None = None) -> bool:
        """Check if a specific strategy is currently in its per-strategy cooldown."""
        now = now or datetime.now(UTC)
        cooldown_until = self.strategy_cooldowns.get(strategy)
        return cooldown_until is not None and now < cooldown_until

    def is_symbol_in_cooldown(self, symbol: str, now: datetime | None = None) -> bool:
        """Check if a specific symbol is currently in its per-symbol cooldown."""
        now = now or datetime.now(UTC)
        cooldown_until = self.symbol_cooldowns.get(symbol.upper())
        return cooldown_until is not None and now < cooldown_until

    def should_flatten(self, now: datetime | None = None) -> bool:
        return self.clock.in_flatten_window(self.config.flatten_minutes_before_close, now)

    # ---- lightweight pre-check (no market data needed) ----

    def is_entry_permitted(self, signal: Signal, now: datetime | None = None) -> RiskDecision:
        """Lightweight gate for halts, cooldowns, and time windows.

        Run before fetching market data so expensive data calls are skipped
        when the entry is already blocked.
        """
        cfg = self.config
        symbol = signal.symbol.upper()
        strategy = signal.strategy or "manual"

        if self.hard_halted:
            return RiskDecision(False, f"hard halt active: {self.hard_halt_reason}")
        if self.daily_halted:
            return RiskDecision(False, "daily loss halt active")
        if self.in_cooldown(now):
            return RiskDecision(False, "loss-streak cooldown active")
        if self.is_strategy_in_cooldown(strategy, now):
            return RiskDecision(False, f"strategy '{strategy}' cooldown active")
        if self.is_symbol_in_cooldown(symbol, now):
            return RiskDecision(False, f"ticker-specific cooldown active for {symbol}")
        if not self.clock.in_entry_window(cfg.no_entry_minutes_before_close, now):
            return RiskDecision(False, "outside entry window (market closed or too near close)")
        return RiskDecision(True, "permitted")

    # ---- full entry evaluation ----

    def evaluate_entry(
        self,
        signal: Signal,
        ctx: AccountContext,
        bars: pd.DataFrame,
        now: datetime | None = None,
    ) -> RiskDecision:
        """Evaluate a proposed entry and return a sized order or a rejection."""
        # 1. Lightweight pre-check (halts, cooldowns, time window)
        pre = self.is_entry_permitted(signal, now)
        if not pre.approved:
            return pre

        cfg = self.config
        symbol = signal.symbol.upper()

        # 2. Dedup: block if an entry order for this symbol is already in-flight
        if symbol in [s.upper() for s in ctx.pending_entry_symbols]:
            return RiskDecision(False, f"order already pending for {symbol}")

        # 3. Exposure limits
        if any(p.symbol == symbol for p in ctx.positions):
            return RiskDecision(False, f"position already open in {symbol}")
        if len(ctx.positions) >= cfg.max_open_positions:
            return RiskDecision(False, f"max open positions ({cfg.max_open_positions}) reached")

        # 3b. Daily trade cap — hard ceiling regardless of capital remaining
        if ctx.day_trades_today >= cfg.max_daily_trades:
            return RiskDecision(False, f"daily trade cap ({cfg.max_daily_trades}) reached")

        # 4. Market data quality
        if bars.empty:
            return RiskDecision(False, "no market data")
        price = signal.price or float(bars["close"].iloc[-1])
        if price < cfg.min_price:
            return RiskDecision(False, f"price {price:.2f} below minimum {cfg.min_price}")
        recent = bars.tail(30)
        avg_dollar_vol = float((recent["close"] * recent["volume"]).mean())
        if avg_dollar_vol < cfg.min_avg_dollar_volume:
            return RiskDecision(False, f"illiquid: avg ${avg_dollar_vol:,.0f}/min below minimum")

        # 5. PDT protection (rolling window)
        pdt_count = ctx.rolling_day_trades if ctx.rolling_day_trades > 0 else ctx.day_trades_today
        if pdt_count >= PDT_MAX_DAY_TRADES and ctx.equity < PDT_EQUITY_MIN:
            if not ctx.is_paper:
                return RiskDecision(False, "PDT guard: 3 day trades used in rolling window and equity < $25k (live)")
            if not self._pdt_warned:
                self._pdt_warned = True
                applog.warning(
                    "risk",
                    "PDT note: this pace of day trading would exceed the pattern-day-trader "
                    "limit on a live account under $25k",
                )

        # 6. Stop synthesis
        stop_loss = signal.stop_loss
        atr = None
        if "atr14" in bars.columns and pd.notna(bars["atr14"].iloc[-1]):
            atr = float(bars["atr14"].iloc[-1])
        if stop_loss is None:
            if atr is None or atr <= 0:
                return RiskDecision(False, "no stop provided and ATR unavailable")
            stop_loss = (
                price - 1.5 * atr if signal.action == SignalAction.ENTER_LONG else price + 1.5 * atr
            )

        # 7. Minimum stop distance enforcement
        if cfg.min_stop_pct > 0:
            min_dist = price * (cfg.min_stop_pct / 100.0)
            if signal.action == SignalAction.ENTER_LONG and stop_loss > price - min_dist:
                stop_loss = round(price - min_dist, 4)
            elif signal.action == SignalAction.ENTER_SHORT and stop_loss < price + min_dist:
                stop_loss = round(price + min_dist, 4)

        # 8. Stop geometry validation (direction sanity check)
        if signal.action == SignalAction.ENTER_LONG and stop_loss >= price:
            return RiskDecision(False, f"long stop must be below entry ({stop_loss:.4f} >= {price:.4f})")
        if signal.action == SignalAction.ENTER_SHORT and stop_loss <= price:
            return RiskDecision(False, f"short stop must be above entry ({stop_loss:.4f} <= {price:.4f})")

        stop_distance = abs(price - stop_loss)
        min_distance = max(price * 0.0005, 0.01)
        if stop_distance < min_distance:
            return RiskDecision(False, f"stop too tight ({stop_distance:.4f})")

        # 9. Fixed % position sizing (unchanged from Original)
        risk_amount = ctx.equity * cfg.risk_per_trade_pct / 100.0
        qty = int(risk_amount / stop_distance)
        max_notional = ctx.equity * cfg.max_position_pct / 100.0
        qty = min(qty, int(max_notional / price))
        
        if self.de_risked_mode:
            qty = int(qty * (cfg.derisk_capital_pct / 100.0))
            
        if signal.action == SignalAction.ENTER_LONG:
            qty = min(qty, int(max(0.0, ctx.cash) / price))
        if qty < 1:
            return RiskDecision(False, "computed size below 1 share (risk budget or cash too small)")

        # 10. Take-profit synthesis and direction validation
        side = OrderSide.BUY if signal.action == SignalAction.ENTER_LONG else OrderSide.SELL
        take_profit = signal.take_profit
        # When a scale_out_target is set the strategy is using "bank half, trail half":
        # the partial scale-out IS the intended partial exit, and the runner must have no
        # hard ceiling.  Skip auto-synthesis so the trailing stop can let it run freely.
        if take_profit is None and not signal.omit_take_profit and signal.scale_out_target is None:
            take_profit = (
                price + 2.0 * stop_distance if side == OrderSide.BUY else price - 2.0 * stop_distance
            )
        elif take_profit is not None:
            # Validate direction
            if signal.action == SignalAction.ENTER_LONG and take_profit <= price:
                return RiskDecision(False, f"long target must be above entry ({take_profit:.4f} <= {price:.4f})")
            if signal.action == SignalAction.ENTER_SHORT and take_profit >= price:
                return RiskDecision(False, f"short target must be below entry ({take_profit:.4f} >= {price:.4f})")

        scale_out_target = signal.scale_out_target
        if scale_out_target is not None:
            if signal.action == SignalAction.ENTER_LONG and scale_out_target <= price:
                return RiskDecision(False, f"long scale-out must be above entry ({scale_out_target:.4f} <= {price:.4f})")
            if signal.action == SignalAction.ENTER_SHORT and scale_out_target >= price:
                return RiskDecision(False, f"short scale-out must be below entry ({scale_out_target:.4f} >= {price:.4f})")

        # 11. Broker-safe bracket geometry
        executable_stop = round(float(stop_loss), 2)
        executable_entry = round(float(price), 2)
        if side == OrderSide.BUY and executable_stop >= executable_entry:
            executable_stop = round(executable_entry - 0.01, 2)
        elif side == OrderSide.SELL and executable_stop <= executable_entry:
            executable_stop = round(executable_entry + 0.01, 2)
        if executable_stop <= 0:
            return RiskDecision(False, "broker-valid bracket geometry unavailable at current price")

        # 12. Order type selection
        entry_type = str(getattr(cfg, "entry_order_type", "market") or "market").lower().strip()
        if entry_type == "limit":
            order_type = OrderType.LIMIT
            max_slippage_pct = 0.0015
            limit_price = round(price * (1 + max_slippage_pct), 2) if side == OrderSide.BUY else round(price * (1 - max_slippage_pct), 2)
        else:
            order_type = OrderType.MARKET
            limit_price = None

        order = OrderRequest(
            symbol=symbol,
            side=side,
            qty=qty,
            order_type=order_type,
            limit_price=limit_price,
            stop_loss=executable_stop,
            take_profit=round(take_profit, 2) if take_profit is not None else None,
            scale_out_target=round(scale_out_target, 2) if scale_out_target is not None else None,
            trail_stop_dist=round(signal.trail_stop_dist, 4) if signal.trail_stop_dist is not None else None,
            strategy=signal.strategy,
            reason=signal.reason,
        )
        return RiskDecision(True, f"sized {qty} shares, risk ${risk_amount:,.0f}", order)

    def status(self) -> dict:
        return {
            "hard_halted": self.hard_halted,
            "hard_halt_reason": self.hard_halt_reason,
            "daily_halted": self.daily_halted,
            "consecutive_losses": self.consecutive_losses,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "config": self.config.model_dump(),
        }
