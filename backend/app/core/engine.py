"""TradingEngine -- the live orchestrator.

Async loop wiring every subsystem together, one tick at a time:

    data poll -> paper fill simulation / broker fill poll -> portfolio
    -> session roll -> kill switches -> EOD flatten
    -> strategies -> AI signal pipeline -> risk sizing -> broker
    -> equity marking -> UI broadcast

The identical strategy/risk/fill code paths run inside the backtester, so
behavior validated offline is the behavior that trades.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.ai.insights import InsightEngine
from app.ai.model import SignalModel
from app.ai.regime import detect_regime
from app.backtest.metrics import compute_metrics
from app.brokers.base import Broker, make_broker
from app.brokers.paper import PaperBroker
from app.config import DATA_DIR, MODELS_DIR, RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import (
    EngineState,
    Order,
    OrderRequest,
    OrderStatus,
    OrderSide,
    OrderType,
    Regime,
    SignalAction,
    utcnow,
)
from app.core.logging import applog
from app.core.scanner import MarketScanner, ScannerOutcome
from app.data.manager import DataManager, make_provider
from app.db.database import Database
from app.indicators.ta import enrich
from app.portfolio.tracker import PortfolioTracker
from app.risk.manager import AccountContext, RiskManager
from app.strategies import SignalPipeline, Strategy, create_strategies
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts

ET = ZoneInfo("America/New_York")

MAX_CONSECUTIVE_TICK_ERRORS = 30
EQUITY_PERSIST_EVERY_TICKS = 12
METRICS_BROADCAST_EVERY_TICKS = 6


class TradingEngine:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.publish: Callable[[str, Any], None] = lambda _t, _d: None

        self.state: EngineState = EngineState.STOPPED
        self.mode: str = settings.mode
        self.last_error: str = ""

        self.model = SignalModel(MODELS_DIR)
        self.insights = InsightEngine(settings.anthropic_api_key)

        self.watchlist: list[str] = db.get_setting("watchlist") or settings.watchlist_symbols()
        self._base_watchlist: list[str] = list(self.watchlist)  # fallback when scanner yields nothing
        stored_risk = db.get_setting("risk_config") or {}
        self.risk_config = RiskConfig(**{**settings.risk_config().model_dump(), **stored_risk})

        # Built by start() / ensure_data()
        self.clock = MarketClock(always_open=(self.mode == "demo"))
        self.data: DataManager | None = None
        self.broker: Broker | None = None
        self.risk: RiskManager | None = None
        self.portfolio: PortfolioTracker | None = None
        self.pipeline: SignalPipeline | None = None
        self.strategies: list[Strategy] = create_strategies(db.get_setting("strategies"))

        # Dynamic market scanner — disabled in demo mode
        self.scanner: MarketScanner | None = None
        self._last_scan_time: datetime | None = None
        # Refresh interval in seconds (default 15 min, overridable via settings)
        self._scanner_refresh_sec: float = getattr(settings, "scanner_refresh_minutes", 15) * 60.0

        self.recent_orders: deque[Order] = deque(maxlen=200)
        self._regimes: dict[str, Regime] = {}
        self._flattened_sessions: set = set()
        self._task: asyncio.Task | None = None
        self._tick_count = 0
        self._consec_errors = 0
        self._trades_since_insight = 0

    # ------------------------------------------------------------------
    # data availability (charts work even while the engine is stopped)
    # ------------------------------------------------------------------

    async def ensure_data(self, mode: str | None = None) -> DataManager:
        mode = mode or self.mode
        provider_name = self.settings.resolve_data_provider(mode)
        if self.data is not None and self.data.provider.name == provider_name:
            return self.data
        if self.data is not None:
            await self.data.close()
        provider = make_provider(provider_name, self.settings)
        self.data = DataManager(provider, DATA_DIR / "bars_cache.db")
        applog.info("engine", f"Data provider ready: {provider_name}")
        return self.data

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    async def start(self, mode: str | None = None, confirm: str = "") -> None:
        if self.state == EngineState.RUNNING:
            raise RuntimeError("Engine is already running")
        if self.state == EngineState.HALTED:
            raise RuntimeError("Engine is halted by the risk kill switch -- reset the halt first")
        mode = (mode or self.mode).lower()
        if mode not in ("demo", "paper", "live"):
            raise ValueError(f"Unknown mode {mode!r}")

        if mode == "live":
            if not self.settings.enable_live_trading:
                raise PermissionError("Live trading is disabled. Set ENABLE_LIVE_TRADING=true in .env")
            if confirm != "LIVE":
                raise PermissionError("Live trading requires typed confirmation 'LIVE'")
            if not self.settings.has_alpaca_keys:
                raise PermissionError("Live trading requires Alpaca API keys in .env")

        self.mode = mode
        self.clock = MarketClock(always_open=(mode == "demo"))
        await self.ensure_data(mode)

        if mode == "demo":
            broker_name = "paper_sim"
        elif mode == "paper":
            broker_name = "alpaca" if (self.settings.broker == "alpaca" and self.settings.has_alpaca_keys) else "paper_sim"
        else:
            broker_name = "alpaca"
        if mode == "live" and broker_name != "alpaca":
            raise PermissionError("Live mode requires a real broker (alpaca)")

        settings = self.settings
        if mode == "live" and not settings.alpaca_paper:
            applog.warning("engine", "Starting in LIVE trading mode -- real money at risk")
        self.broker = make_broker(broker_name, settings)
        if isinstance(self.broker, PaperBroker) and mode == "live":
            raise PermissionError("Refusing to run live mode on the paper simulator")
        await self.broker.connect()

        self.risk = RiskManager(self.risk_config, self.clock)
        self.portfolio = PortfolioTracker()
        self.pipeline = SignalPipeline(self.model, self.risk_config.ml_confidence_threshold)
        for s in self.strategies:
            s.reset()
        self._regimes.clear()
        self._flattened_sessions.clear()
        self._tick_count = 0
        self._consec_errors = 0
        self.last_error = ""

        # Initialise dynamic scanner for paper/live modes
        if mode != "demo":
            self.scanner = MarketScanner(
                data_manager=self.data,
                core_watchlist=self._base_watchlist,
                risk_config=self.risk_config,
            )
            applog.info("engine", f"MarketScanner ready — pool={146} symbols, refresh every {int(self._scanner_refresh_sec // 60)} min")
        else:
            self.scanner = None

        await self.data.warmup(self.watchlist)
        if isinstance(self.broker, PaperBroker):
            now = utcnow()
            for symbol, price in self.data.last_prices(self.watchlist).items():
                self.broker.update_price(symbol, price, now)

        account = await self.broker.account()
        
        # 1. Restore Equity History
        history = self.db.equity_history(mode, limit=1000)
        self.portfolio.equity_curve = history
        if history:
            self.portfolio.peak_equity = max(eq for _, eq in history)
            
        today = self.clock.session_date()
        today_points = [eq for ts, eq in history if ts.astimezone(ET).date() == today]
        start_equity = today_points[0] if today_points else account.equity
        self.portfolio.roll_session(today, start_equity)
        
        # 2. Restore Past Trades
        from app.core.domain import TradeRecord
        from app.portfolio.tracker import _OpenLot
        
        recent = self.db.recent_trades(mode, limit=500)
        for t_dict in reversed(recent):
            t = TradeRecord(**t_dict)
            self.portfolio.trades.append(t)
            self.portfolio.realized_pnl += t.pnl
            if t.exit_at.astimezone(ET).date() == today:
                self.portfolio.day_realized_pnl += t.pnl
                self.portfolio.day_trades_today += 1
                
        # 3. Restore Past Orders
        from app.core.domain import Order
        db_orders = self.db.recent_orders(mode, limit=200)
        for o_dict in reversed(db_orders):
            self.recent_orders.append(Order(**o_dict))
                
        # 4. Reconstruct Open Lots
        for pos in await self.broker.positions():
            strat = pos.strategy
            if strat == "alpaca":
                strat = self.db.get_last_strategy(pos.symbol, self.mode)
            
            self.portfolio._lots[pos.symbol.upper()] = _OpenLot(
                qty=pos.qty,
                avg_price=pos.avg_entry_price,
                entry_ts=pos.opened_at,
                strategy=strat,
            )
            
        self.portfolio.peak_equity = max(self.portfolio.peak_equity, account.equity)
        self.portfolio.mark_equity(account.equity, utcnow())

        self.state = EngineState.RUNNING
        self._task = asyncio.create_task(self._run_loop(), name="trading-engine")
        applog.info(
            "engine",
            f"Engine started -- mode={mode}, broker={self.broker.name}, "
            f"data={self.data.provider.name}, watchlist={','.join(self.watchlist)}",
        )
        self.insights.on_model_status(self.model.info())
        self.publish("status", self.status())

    async def stop(self, flatten: bool | None = None) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self.broker is not None and flatten is None:
            flatten = isinstance(self.broker, PaperBroker)  # clean slate for the sim
        if self.broker is not None and flatten:
            try:
                await self.broker.flatten_all(reason="engine stop")
                await self._drain_fills(utcnow())
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"flatten on stop failed: {exc}")
        if self.state != EngineState.HALTED:
            self.state = EngineState.STOPPED
        applog.info("engine", "Engine stopped")
        self.publish("status", self.status())

    async def _refresh_watchlist(self, now: datetime) -> None:
        """Run the dynamic scanner and update the active watchlist.

        Falls back to _base_watchlist on any scanner failure or empty result.
        Warms up data for any newly added symbols.
        """
        if self.scanner is None or self.data is None:
            return
        try:
            outcome, symbols = await self.scanner.run(as_of=now)
            if outcome == ScannerOutcome.SUCCESS_NONEMPTY and symbols:
                new_syms = [s for s in symbols if s not in self.watchlist]
                self.watchlist = symbols
                if new_syms:
                    applog.info("engine", f"[Scanner] Watchlist updated — {len(symbols)} symbols. New: {new_syms}")
                    await self.data.warmup(new_syms)
            elif outcome == ScannerOutcome.FAILED:
                applog.warning("engine", "[Scanner] Scan failed — keeping existing watchlist")
            else:
                applog.info("engine", f"[Scanner] Scan empty (market UNKNOWN/closed) — keeping existing watchlist")
        except Exception as exc:  # noqa: BLE001
            applog.error("engine", f"[Scanner] Refresh raised: {exc} — keeping existing watchlist")

    async def _run_loop(self) -> None:
        interval = self.settings.demo_bar_seconds if self.mode == "demo" else self.settings.poll_interval_sec
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await self._tick(now=utcnow())
                self._consec_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._consec_errors += 1
                self.last_error = str(exc)
                applog.error("engine", f"tick failed ({self._consec_errors}): {exc}")
                if self._consec_errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                    applog.error("engine", "Too many consecutive errors -- stopping engine")
                    self.state = EngineState.STOPPED
                    self.publish("status", self.status())
                    return
            elapsed = asyncio.get_running_loop().time() - started
            await asyncio.sleep(max(0.25, interval - elapsed))

    # ------------------------------------------------------------------
    # the tick
    # ------------------------------------------------------------------

    async def _tick(self, now: datetime | None = None) -> None:
        assert self.data and self.broker and self.risk and self.portfolio and self.pipeline
        self._tick_count += 1
        now = now or utcnow()

        # Periodically refresh the watchlist via dynamic scanner (both live and backtest)
        if self.scanner is not None and self.mode != "demo":
            # Using real timestamps here ensures replay correctly spans time
            if (
                self._last_scan_time is None
                or (now.timestamp() - self._last_scan_time) >= self._scanner_refresh_sec
            ):
                self._last_scan_time = now.timestamp()
                await self._refresh_watchlist(now)

        new_closed = await self.data.poll(self.watchlist)

        # 1. advance fill simulation / poll real fills
        if isinstance(self.broker, PaperBroker):
            for symbol, bars in new_closed.items():
                for ts, row in bars.iterrows():
                    self.broker.process_bar(symbol, row, (ts + timedelta(minutes=1)).to_pydatetime())
        elif hasattr(self.broker, "poll_fills"):
            await self.broker.poll_fills()
        await self._drain_fills(now)

        account = await self.broker.account()
        positions = await self.broker.positions()

        # 2. session roll
        session = self.clock.session_date(now)
        if self.portfolio.roll_session(session, account.equity):
            self.risk.roll_session(session)
            self.insights.on_performance(self.portfolio.stats(), 0.0)

        # 3. kill switches
        ctx = AccountContext(
            equity=account.equity,
            cash=account.cash,
            positions=positions,
            day_pnl=self.portfolio.day_pnl(account.equity),
            session_start_equity=self.portfolio.session_start_equity or account.equity,
            peak_equity=self.portfolio.peak_equity,
            day_trades_today=self.portfolio.day_trades_today,
            is_paper=self.broker.is_paper,
        )
        halt = self.risk.check_halts(ctx, now=now)
        if halt == "hard":
            await self.broker.flatten_all(reason="max drawdown kill switch")
            await self._drain_fills(now)
            self.state = EngineState.HALTED
            self.insights.on_risk_event(
                "Kill switch tripped", self.risk.hard_halt_reason, severity="danger"
            )
            self.publish("status", self.status())
        elif halt == "daily":
            await self.broker.flatten_all(reason="daily loss halt")
            await self._drain_fills(now)
            self.insights.on_risk_event(
                "Daily loss limit hit",
                f"Trading paused until the next session (day P&L {ctx.day_pnl:+,.2f}).",
                severity="danger",
            )

        # 4. end-of-day flatten
        if (
            self.state == EngineState.RUNNING
            and positions
            and self.risk.should_flatten(now)
            and session not in self._flattened_sessions
        ):
            self._flattened_sessions.add(session)
            applog.info("engine", "End-of-day window -- flattening all positions")
            await self.broker.flatten_all(reason="end of day")
            await self._drain_fills(now)

        # 5. strategy evaluation on newly closed bars
        can_trade = (
            self.state == EngineState.RUNNING
            and not self.risk.daily_halted
            and (self.clock.is_open(now) or self.mode == "demo")
        )
        if can_trade and new_closed:
            pos_by_symbol = {p.symbol: p for p in positions}
            for symbol in new_closed:
                await self._evaluate_symbol(symbol, pos_by_symbol.get(symbol), account.equity, now)
            await self._drain_fills(now)

        # 6. mark equity + persist
        account = await self.broker.account() if new_closed else account
        self.portfolio.mark_equity(account.equity, now)
        if self._tick_count % EQUITY_PERSIST_EVERY_TICKS == 0:
            self.db.save_equity(account.equity, account.cash, self.mode, now)

        # 6b. Profit Sweep Check
        target = (self.portfolio.session_start_equity * self.risk_config.profit_sweep_pct) / 100.0
        if not self.risk.de_risked_mode and self.portfolio.day_pnl(account.equity) >= target:
            await self._execute_profit_sweep(positions, account, target)

        # 7. broadcast
        self._broadcast_tick(account, now, new_closed)

    async def _execute_profit_sweep(self, positions, account, target: float) -> None:
        applog.info("engine", f"Profit Sweep Triggered! Day P&L >= {target:.2f}. Harvesting profits...")
        target_realized = target
        shortfall = target_realized - self.portfolio.day_realized_pnl
        if shortfall > 0:
            winners = sorted(
                [p for p in positions if float(p.unrealized_pnl or 0) > 0],
                key=lambda p: float(p.unrealized_pnl or 0),
                reverse=True
            )
            harvested = 0.0
            for w in winners:
                if harvested >= shortfall:
                    break
                pnl = float(w.unrealized_pnl)
                applog.trade("engine", f"Harvesting {w.symbol} for +${pnl:.2f} profit")
                await self.broker.close_position(w.symbol, reason="profit sweep")
                harvested += pnl
        
        self.risk.de_risked_mode = True
        applog.info("engine", "Portfolio De-Risked: Future trades will be sized at 25%")

    async def _evaluate_symbol(self, symbol: str, position, equity: float, now: datetime) -> None:  # noqa: ANN001
        assert self.data and self.broker and self.risk and self.pipeline
        if position is not None:
            lot = self.portfolio._lots.get(symbol.upper())
            if lot:
                position.strategy = lot.strategy
        df = enrich(self.data.frame(symbol, "1Min", limit=600))
        if df.empty or len(df) < 30:
            return

        regime, details = detect_regime(df)
        if self._regimes.get(symbol) != regime:
            self._regimes[symbol] = regime
            self.publish("insight", self.insights.on_regime_change(symbol, regime, details).model_dump(mode="json"))

        sctx = StrategyContext(position=position, equity=equity, regime=regime, now=now)
        
        # --- Event Detection ---
        event_type, facts = detect_event_and_facts(symbol, df, rs_score=sctx.rs_score)
        sctx.event_type = event_type
        sctx.facts = facts

        signals = []
        for strat in self.strategies:
            if not strat.enabled:
                continue
            try:
                sig = strat.on_bar(sctx, symbol, df)
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"strategy {strat.name} failed on {symbol}: {exc}")
                continue
            if sig is not None:
                signals.append(sig)
        if not signals:
            return

        for sig in signals:
            if sig.action == SignalAction.EXIT:
                if position is not None:
                    applog.info("engine", f"{symbol}: strategy exit -- {sig.reason}")
                    await self.broker.close_position(symbol, reason=sig.reason)
                continue
            if sig.action == SignalAction.SCALE_OUT_HALF:
                if position is not None:
                    scale_qty = abs(position.qty) / 2.0
                    remaining_qty = abs(position.qty) - scale_qty
                    applog.info("engine", f"{symbol}: strategy scale out -- {sig.reason}")
                    
                    # Update resting stop-loss on broker to perfectly match the remaining quantity
                    await self.broker.resize_protective_orders(symbol, remaining_qty)
                    
                    req = OrderRequest(
                        symbol=symbol,
                        side=OrderSide.SELL if position.qty > 0 else OrderSide.BUY,
                        qty=scale_qty,
                        order_type=OrderType.MARKET,
                        strategy=sig.strategy,
                        reason=sig.reason
                    )
                    order = await self.broker.submit(req)
                    self.recent_orders.appendleft(order)
                    self.db.save_order(order, self.mode)
                continue
            account = await self.broker.account()
            ctx = AccountContext(
                equity=account.equity,
                cash=account.cash,
                positions=await self.broker.positions(),
                day_pnl=self.portfolio.day_pnl(account.equity),
                session_start_equity=self.portfolio.session_start_equity or account.equity,
                peak_equity=self.portfolio.peak_equity,
                day_trades_today=self.portfolio.day_trades_today,
                is_paper=self.broker.is_paper,
            )
            decision = self.risk.evaluate_entry(sig, ctx, df, now=now)
            if not decision.approved:
                self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=decision.reason).model_dump(mode="json"))
                continue
            order = await self.broker.submit(decision.order)
            self.recent_orders.appendleft(order)
            self.db.save_order(order, self.mode)
            self.publish("insight", self.insights.on_signal(sig, gated=False).model_dump(mode="json"))
            self.publish("orders", self.orders_payload())

    async def _drain_fills(self, now: datetime) -> None:
        assert self.broker and self.portfolio and self.risk
        fills = self.broker.drain_fills()
        if not fills:
            return
        order_by_id = {o.id: o for o in self.recent_orders}
        for fill in fills:
            order = order_by_id.get(fill.order_id)
            if order is not None and order.status != OrderStatus.FILLED:
                # Paper orders share objects and are already updated; Alpaca
                # orders are snapshots that need their fill state applied.
                order.status = OrderStatus.FILLED
                order.filled_qty = fill.qty
                order.filled_avg_price = fill.price
                order.filled_at = fill.ts
                self.db.save_order(order, self.mode)
            trade = self.portfolio.on_fill(fill)
            if trade is not None:
                self.risk.on_trade_closed(trade, now=now)
                self.db.save_trade(trade, self.mode)
                self.publish("trade", trade.model_dump(mode="json"))
                self._trades_since_insight += 1
                if self._trades_since_insight >= 5:
                    self._trades_since_insight = 0
                    day_pnl = self.portfolio.day_pnl((await self.broker.account()).equity)
                    self.publish(
                        "insight",
                        self.insights.on_performance(self.portfolio.stats(), day_pnl).model_dump(mode="json"),
                    )
            else:
                stop = None
                if order is not None and order.stop_loss is not None:
                    stop = order.stop_loss
                elif isinstance(self.broker, PaperBroker):
                    pos = self.broker._positions.get(fill.symbol)
                    stop = pos.stop_loss if pos is not None else None
                self.portfolio.note_stop(fill.symbol, stop)
        self.publish("orders", self.orders_payload())

    # ------------------------------------------------------------------
    # broadcast payloads
    # ------------------------------------------------------------------

    def _broadcast_tick(self, account, now: datetime, new_closed: dict) -> None:  # noqa: ANN001
        assert self.portfolio is not None
        self.publish("account", {
            "equity": account.equity,
            "cash": account.cash,
            "buying_power": account.buying_power,
            "day_pnl": round(self.portfolio.day_pnl(account.equity), 2),
            "day_pnl_pct": round(
                self.portfolio.day_pnl(account.equity)
                / (self.portfolio.session_start_equity or account.equity or 1.0) * 100.0, 3,
            ),
            "drawdown_pct": round(self.portfolio.drawdown_pct(account.equity), 2),
        })
        self.publish("quotes", self.quotes_payload())
        asyncio.create_task(self._publish_positions())
        for symbol, bars in new_closed.items():
            last_ts = bars.index[-1]
            row = bars.iloc[-1]
            self.publish("bar", {
                "symbol": symbol,
                "bar": {
                    "t": int(last_ts.timestamp()),
                    "o": round(float(row["open"]), 4),
                    "h": round(float(row["high"]), 4),
                    "l": round(float(row["low"]), 4),
                    "c": round(float(row["close"]), 4),
                    "v": float(row["volume"]),
                },
            })
        if self._tick_count % METRICS_BROADCAST_EVERY_TICKS == 0:
            self.publish("metrics", self.metrics_payload())
        self.publish("status", self.status())

    async def _publish_positions(self) -> None:
        if self.broker is None:
            return
        try:
            positions = await self.broker.positions()
        except Exception:  # noqa: BLE001
            return
        out = []
        for p in positions:
            payload = p.to_payload()
            lot = self.portfolio._lots.get(p.symbol.upper())
            if lot:
                payload["strategy"] = lot.strategy
            out.append(payload)
        self.publish("positions", out)

    def quotes_payload(self) -> list[dict]:
        if self.data is None:
            return []
        out = []
        for symbol in self.watchlist:
            df = self.data.frame(symbol, "1Min")
            if df.empty:
                continue
            session = df.index.tz_convert(ET).date
            today = session == session[-1]
            day_open = float(df.loc[today, "open"].iloc[0])
            price = float(df["close"].iloc[-1])
            out.append({
                "symbol": symbol,
                "price": round(price, 2),
                "change_pct": round((price / day_open - 1.0) * 100.0, 2) if day_open else 0.0,
                "volume": float(df.loc[today, "volume"].sum()),
                "regime": self._regimes.get(symbol),
            })
        return out

    def orders_payload(self) -> list[dict]:
        return [o.model_dump(mode="json") for o in list(self.recent_orders)[:60]]

    def metrics_payload(self) -> dict:
        if self.portfolio is None:
            return {"stats": {}, "metrics": {}, "equity_curve": []}
        curve = self.portfolio.equity_curve[-600:]
        start_eq = self.portfolio.equity_curve[0][1] if self.portfolio.equity_curve else 0.0
        return {
            "stats": self.portfolio.stats(),
            "metrics": compute_metrics(self.portfolio.equity_curve, self.portfolio.trades, start_eq or 1.0),
            "equity_curve": [[ts.isoformat(), round(eq, 2)] for ts, eq in curve],
        }

    def status(self) -> dict:
        return {
            "state": self.state,
            "mode": self.mode,
            "provider": self.data.provider.name if self.data else self.settings.resolve_data_provider(),
            "broker": self.broker.name if self.broker else None,
            "market": self.clock.status(),
            "watchlist": self.watchlist,
            "risk": self.risk.status() if self.risk else {"config": self.risk_config.model_dump()},
            "model": self.model.info(),
            "live_trading_enabled": self.settings.enable_live_trading,
            "has_alpaca_keys": self.settings.has_alpaca_keys,
            "tick": self._tick_count,
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------
    # manual operations (REST)
    # ------------------------------------------------------------------

    async def manual_order(self, req: OrderRequest) -> Order:
        if self.state != EngineState.RUNNING or self.broker is None:
            raise RuntimeError("Engine is not running")
        if self.risk and self.risk.hard_halted:
            raise RuntimeError("Hard halt active -- reset the kill switch first")
        req.strategy = "manual"
        order = await self.broker.submit(req)
        self.recent_orders.appendleft(order)
        self.db.save_order(order, self.mode)
        await self._drain_fills(utcnow())
        self.publish("orders", self.orders_payload())
        await self._publish_positions()
        return order

    async def close_symbol(self, symbol: str) -> Order | None:
        if self.broker is None:
            raise RuntimeError("Engine is not running")
        order = await self.broker.close_position(symbol, reason="manual close")
        if order is not None:
            self.recent_orders.appendleft(order)
            self.db.save_order(order, self.mode)
        await self._drain_fills(utcnow())
        await self._publish_positions()
        return order

    async def flatten(self) -> None:
        if self.broker is None:
            raise RuntimeError("Engine is not running")
        await self.broker.flatten_all(reason="manual flatten")
        await self._drain_fills(utcnow())
        await self._publish_positions()

    def reset_halt(self) -> None:
        if self.risk is not None:
            self.risk.reset_hard_halt()
        if self.state == EngineState.HALTED:
            self.state = EngineState.STOPPED
        self.publish("status", self.status())

    async def set_watchlist(self, symbols: list[str]) -> list[str]:
        cleaned = sorted({s.strip().upper() for s in symbols if s.strip()})
        if not cleaned:
            raise ValueError("Watchlist cannot be empty")
        if len(cleaned) > 30:
            raise ValueError("Watchlist is capped at 30 symbols")
        added = [s for s in cleaned if s not in self.watchlist]
        self.watchlist = cleaned
        self.db.set_setting("watchlist", cleaned)
        if self.data is not None and added:
            await self.data.warmup(added)
        self.publish("status", self.status())
        self.publish("quotes", self.quotes_payload())
        return cleaned

    def update_risk_config(self, partial: dict) -> RiskConfig:
        merged = {**self.risk_config.model_dump(), **partial}
        self.risk_config = RiskConfig(**merged)  # validates bounds
        self.db.set_setting("risk_config", self.risk_config.model_dump())
        if self.risk is not None:
            self.risk.config = self.risk_config
        if self.pipeline is not None:
            self.pipeline.ml_threshold = self.risk_config.ml_confidence_threshold
        applog.info("risk", f"Risk config updated: {partial}")
        self.publish("status", self.status())
        return self.risk_config

    def update_strategy(self, name: str, enabled: bool | None = None, params: dict | None = None) -> dict:
        strat = next((s for s in self.strategies if s.name == name), None)
        if strat is None:
            raise ValueError(f"Unknown strategy {name!r}")
        if enabled is not None:
            strat.enabled = enabled
        if params:
            strat.params.update(params)
        overrides = self.db.get_setting("strategies") or {}
        overrides[name] = {"enabled": strat.enabled, "params": strat.params}
        self.db.set_setting("strategies", overrides)
        applog.info("engine", f"Strategy {name}: enabled={strat.enabled}")
        return strat.describe()

    async def train_model(self, symbols: list[str] | None, days: int = 30) -> dict:
        data = await self.ensure_data()
        symbols = [s.upper() for s in (symbols or self.watchlist)]
        end = utcnow()
        start = end - timedelta(days=days)
        frames = {}
        for symbol in symbols:
            df = await data.history(symbol, "1Min", start, end)
            if not df.empty:
                frames[symbol] = df
        if not frames:
            raise ValueError("No training data available for the requested symbols")
        applog.info("ai.model", f"Training on {len(frames)} symbols, {days} days of 1m bars...")
        info = await asyncio.to_thread(
            self.model.train, frames, self.settings.ml_horizon_bars, 0.10
        )
        self.publish("insight", self.insights.on_model_status(info).model_dump(mode="json"))
        self.publish("status", self.status())
        return info

    async def shutdown(self) -> None:
        await self.stop(flatten=False)
        if self.data is not None:
            await self.data.close()
        self.db.close()
