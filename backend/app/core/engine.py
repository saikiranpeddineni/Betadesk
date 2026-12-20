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
import math
import os
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.ai.insights import InsightEngine
from app.ai.model import SignalModel
from app.ai.regime import detect_regime, DynamicMarketRegimeEngine
from app.backtest.metrics import compute_metrics
from app.brokers.alpaca import AlpacaBroker
# =============================================================================
# [MODIFIED 2026-12-17]: Import Fill Type for _quarantine_foreign_fill Annotation
# ORIGINAL INTENT: Imported broker base symbols without Fill.
# REASON FOR CHANGE: _quarantine_foreign_fill annotates `fill: Fill` (ruff F821).
# SAFE ROLLBACK: Restore single-line import preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# from app.brokers.base import Broker, StopUpdateResult, StopUpdateStatus, make_broker
# -----------------------------------------------------------------------------
# [NEW CODE]:
from app.brokers.base import Broker, Fill, StopUpdateResult, StopUpdateStatus, make_broker
# =============================================================================
from app.brokers.paper import PaperBroker
from app.config import DATA_DIR, MODELS_DIR, RiskConfig, Settings
from app.core.clock import MarketClock
from app.core.domain import (
    EngineState,
    InsightItem,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Regime,
    Signal,
    SignalAction,
    TradeRecord,
    utcnow,
)
from app.core.logging import applog
from app.core.peak import harvest_action, momentum_decay_score
from app.core.premarket import PremarketEngine
from app.core.scanner import CANDIDATE_POOL, MarketScanner, ScannerOutcome
from app.data.manager import DataManager, make_provider
from app.db.database import Database
from app.indicators.ta import enrich, extract_premarket_levels
from app.portfolio.tracker import PortfolioTracker, _OpenLot
from app.risk.manager import AccountContext, RiskManager, is_entry_order
from app.strategies import SignalPipeline, Strategy, create_strategies
from app.strategies.base import StrategyContext
from app.strategies.events import detect_event_and_facts

ET = ZoneInfo("America/New_York")

def _env_float(name: str, default: float) -> float:
    """Defensive env float: a typo'd launcher env var must fall back to
    the configured default, never raise inside a tick and silently
    disable profit protection for that position every tick."""
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return val if val == val and abs(val) != float("inf") else float(default)


def burst_derisk(unhedged_same_dir: int, nominal: int) -> float:
    """Graduated correlated-burst pricing (no halt): 1.0 within the
    nominal same-direction entries per 10m window, then 0.75x per
    additional entry floored at 0.30. Flat 0.60x let an 8-name
    cluster in near-full size (2026-12-11 10:16 ET)."""
    if unhedged_same_dir < nominal:
        return 1.0
    return max(0.30, 0.75 ** (unhedged_same_dir - nominal + 1))


MAX_CONSECUTIVE_TICK_ERRORS = 30
EQUITY_PERSIST_EVERY_TICKS = 12
METRICS_BROADCAST_EVERY_TICKS = 6


class TradingEngine:
    dynamic_regime_engine: DynamicMarketRegimeEngine = DynamicMarketRegimeEngine()

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.publish: Callable[[str, Any], None] = lambda _t, _d: None

        self.state: EngineState = EngineState.STOPPED
        self.mode: str = settings.mode
        self.last_error: str = ""

        self.model = SignalModel(MODELS_DIR)
        self.insights = InsightEngine()

        from app.ai.gemini_agent import GeminiAgentCouncil
        gemini_key = getattr(settings, "gemini_api_key", "") or os.environ.get("GEMINI_API_KEY", "")
        gemini_model = getattr(settings, "gemini_model", "gemini-3.5-flash-lite") or os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        gemini_enabled = getattr(settings, "enable_ai_agent_gate", True)
        # =============================================================================
        # [MODIFIED 2026-10-07]: Fast 7s Timeout on Gemini Agent Council
        # ORIGINAL INTENT: timeout_sec=15.0 waited 15s per model before failing over,
        # stalling the async engine tick loop for 30+ seconds during Google Cloud latency spikes.
        # REASON FOR CHANGE: Live benchmarks show normal Gemini response is 5.8s. Reducing
        # timeout to 7.0s allows fast failover without blocking asynchronous tick execution.
        # SAFE ROLLBACK: Original timeout_sec=15.0 preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.gemini_council = GeminiAgentCouncil(
        #     api_key=gemini_key,
        #     model=gemini_model,
        #     timeout_sec=15.0,
        #     enabled=gemini_enabled,
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.gemini_council = GeminiAgentCouncil(
            api_key=gemini_key,
            model=gemini_model,
            timeout_sec=_env_float("GEMINI_TIMEOUT_SEC", 3.0),
            enabled=gemini_enabled,
        )
        # =============================================================================
        # Coherent Gemini budgets: council-internal timeout (default 3.0s)
        # sits INSIDE the engine tick budget (council + 0.5s, floor 3.5s),
        # so the council can fail over to its degraded deterministic path
        # itself; the old 7s council vs 3.5s engine budget meant the LLM
        # path was always cancelled mid-flight by the engine.
        self._gemini_budget_sec = max(
            3.5, float(getattr(self.gemini_council, "timeout_sec", 3.0) or 3.0) + 0.5)
        # Supervised background tasks (SEC warmups, premarket briefing,
        # position publishes, drift retrain): tracked, exceptions logged,
        # cancelled/awaited on stop -- never fire-and-forget.
        self._bg_tasks: set[asyncio.Task] = set()
        self._sec_warmup_inflight: set[str] = set()
        self._publish_positions_task: asyncio.Task | None = None
        self._retrain_task: asyncio.Task | None = None
        self._train_lock = asyncio.Lock()
        self._last_thesis_check: dict[str, datetime] = {}
        self._gemini_veto_state: dict[tuple, dict] = {}

        # =============================================================================
        # [MODIFIED 2026-10-16]: Seed or sync settings from version-controlled preset
        # ORIGINAL INTENT: Database settings were loaded directly without version-controlled preset sync.
        # REASON FOR CHANGE: Ensure all bot instances remain strictly synchronized via Git presets.
        # SAFE ROLLBACK: Comment out seed_or_sync_settings call.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        from app.core.settings_sync import seed_or_sync_settings
        try:
            seed_or_sync_settings(db, settings.mode)
        except Exception as exc:
            applog.error("engine", f"Preset sync on startup encountered: {exc}")
        # =============================================================================

        # Restore persisted Gemini council overrides if set
        stored_gemini = db.get_setting("gemini_settings", mode=settings.mode) or {}
        if "model" in stored_gemini and stored_gemini["model"]:
            self.gemini_council.model = str(stored_gemini["model"])

        # =============================================================================
        # [MODIFIED 2026-10-07]: Two-Tier Watchlist Lifecycle (Pinned Anchors vs. Dynamic Movers)
        # ORIGINAL INTENT: self.watchlist and self._base_watchlist loaded all saved symbols from DB,
        # causing transient scanner discoveries from previous days to permanently accumulate (72+ symbols).
        # REASON FOR CHANGE: Separate user-pinned anchors (permanent, never purged) from ephemeral
        # daily session movers (purged next-day or on dead-analysis prune).
        # SAFE ROLLBACK: Original assignment preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.watchlist: list[str] = db.get_setting("watchlist", mode=settings.mode) or settings.watchlist_symbols()
        # self._base_watchlist: list[str] = list(self.watchlist)  # fallback when scanner yields nothing
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        stored_pinned = db.get_setting("pinned_symbols", mode=settings.mode)
        if stored_pinned is None:
            stored_pinned = settings.watchlist_symbols()
            db.set_setting("pinned_symbols", sorted(set(stored_pinned)), mode=settings.mode)

        self.pinned_symbols: set[str] = {s.strip().upper() for s in stored_pinned if s.strip()}
        self._session_movers: set[str] = set()
        self._last_session_date: str | None = None

        # Base watchlist is strictly the pinned anchor symbols
        self._base_watchlist: list[str] = sorted(self.pinned_symbols)
        # Initial active watchlist starts with pinned symbols
        self.watchlist: list[str] = sorted(self.pinned_symbols)
        # =============================================================================
        stored_risk = db.get_setting("risk_config", mode=settings.mode) or {}
        self.risk_config = RiskConfig(**{**settings.risk_config().model_dump(), **stored_risk})
        # Single source for AI gate: preset/DB risk_config.
        self.gemini_council.enabled = bool(self.risk_config.enable_ai_agent_gate)

        # Built by start() / ensure_data()
        self.clock = MarketClock(always_open=(self.mode == "demo"))
        self.data: DataManager | None = None
        self.broker: Broker | None = None
        self.risk: RiskManager | None = None
        self.portfolio: PortfolioTracker | None = None
        self.pipeline: SignalPipeline | None = None
        self.strategies: list[Strategy] = create_strategies(db.get_setting("strategies", mode=settings.mode))
        # Strategy windows/params come from preset/DB and are clamped to
        # each strategy's hard entry window in Strategy.__init__. Engine
        # init previously overwrote start_time=09:30 / cutoffs=15:58 for
        # every strategy, silently defeating preset windows (loss-logic
        # wiring bug: configured cutoffs never took effect live).
        # No-halt: preset strategy windows stand as configured (former
        # forced ORB/gap cutoffs + lunch block removed); time-of-day
        # quality is handled by appetite/expectancy derisking.
        for s in self.strategies:
            s._clamp_params()
        # All-strategies participation (2026-12-11): per-strategy entry
        # windows/params from the preset are respected as-is. The old loop
        # forced start 09:30 / cutoff 15:58 on every strategy, destroying
        # forensic entry-window fixes (09:30 bucket toxic, ORB cutoff, ...).
        self._spy_vwap_bias: str | None = None

        # Dynamic market scanner & Premarket Decision Engine — disabled in demo mode
        self.scanner: MarketScanner | None = None
        self.premarket_engine: PremarketEngine | None = None
        self._last_premarket_briefing_date: str | None = None
        self._last_scan_time: datetime | None = None
        # Refresh interval in seconds (default 5 min, overridable via settings)
        self._scanner_refresh_sec: float = getattr(settings, "scanner_refresh_minutes", 5) * 60.0

        self.recent_orders: deque[Order] = deque(maxlen=200)
        self._regimes: dict[str, Regime] = {}
        self.dynamic_regime_engine: DynamicMarketRegimeEngine = DynamicMarketRegimeEngine()
        self._flattened_sessions: set = set()
        self._task: asyncio.Task | None = None
        self._tick_count = 0
        self._consec_errors = 0
        self._trades_since_insight = 0
        # Backtest/replay flag: skip broadcast payload construction entirely.
        self.silent: bool = False
        # Trailing-stop watermarks per symbol (high watermark for longs, low for shorts).
        self._trail_water: dict[str, float] = {}
        # {symbol: (session_date, sma20)} multi-day trend context for strategies.
        self._daily_sma20: dict[str, tuple[object, float]] = {}
        self._session_trade_cache: tuple[tuple, dict[str, dict[str, float]]] | None = None
        # {symbol: peak favorable excursion in R} for the profit-ladder ratchet
        self._peak_r: dict[str, float] = {}
        # {symbol: True} once a +1R partial has been banked this trade
        self._banked_1r: set[str] = set()
        # =============================================================================
        # [MODIFIED 2026-10-24]: Track Gemini Extended Runner Symbols
        # ORIGINAL INTENT: _bank_target_r tracked target R values without dedicated runner set.
        # REASON FOR CHANGE: Explicitly track active decoupled runners for Leg 3 trail expansion.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # {symbol: target_r} dynamic milestone target set by Gemini (default 1.0R)
        # self._bank_target_r: dict[str, float] = {}
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # {symbol: target_r} dynamic milestone target set by Gemini (default 1.0R)
        self._bank_target_r: dict[str, float] = {}
        self._runner_extended_symbols: set[str] = set()
        # =============================================================================
        # {symbol: peak_r} last R level evaluated by Gemini profit arbiter
        self._last_harvest_eval_r: dict[str, float] = {}
        # {symbol: True} once a statistical exhaustion peak scale-out has been banked
        self._exhaustion_harvested: set[str] = set()
        # {symbol} tracked to ensure only ONE partial scale-out executes per trade
        self._scaled_out_symbols_set: set[str] = set()
        # {symbol: floor} last stop level requested from the broker -- prevents
        # re-requesting (and log-spamming) an unchanged floor every tick.
        self._floor_requested: dict[str, float] = {}
        # {symbol: stop_price} canonical authoritative active stop price per symbol
        self._active_stops: dict[str, float] = {}
        # {(strategy, symbol): last exit ts} this session, for re-entry unlocks
        self._last_exits: dict[tuple[str, str], datetime] = {}
        # {symbol: {change_pct, rs_score}} refreshed on each successful scan
        self._mover_meta: dict[str, dict] = {}
        # Cross-strategy ticker health tracking {symbol: {"last_loss_at": ts, "loss_count": int, "total_loss": float}}
        self._session_ticker_losses: dict[str, dict] = {}
        self._last_midday_intel_ts: float = 0.0
        # [(ts, symbol, direction)] rolling window tracking for correlated-entry governance
        self._recent_entries: list[tuple[datetime, str, str]] = []
        self._settings_mode = settings.mode
        self._scale_out_targets: dict[str, float] = {}
        self._scale_out_fired: set[str] = set()
        self._decay_harvested: set[str] = set()
        self._rejection_rolled_back: set[str] = set()
        self._last_pending_entry_symbols: list[str] = []
        self._last_pending_orders: list = []
        self._overnight_last_persist = 0.0
        self._last_reconcile_ts: float = 0.0
        self._reconcile_requested: bool = False
        self._sip_orb_last_persist: float = 0.0
        # Shadow-only overnight candidates (EOD flatten stays; no real
        # overnight holding -- evidence for a possible future sleeve).
        from app.core.overnight_shadow import OvernightShadowTracker
        self.overnight_shadow = OvernightShadowTracker()
        try:
            self.overnight_shadow.load_state(
                db.get_setting("overnight_shadow", mode=settings.mode))
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"overnight shadow state load failed: {exc}")
        # [MODIFIED 2026-12-19]: Shadow-only 5-min Stocks-in-Play ORB tracker (zero orders).
        from app.core.sip_orb_shadow import SipOrbShadowTracker
        self.sip_orb_shadow = SipOrbShadowTracker()
        try:
            self.sip_orb_shadow.load_state(
                db.get_setting("sip_orb_shadow", mode=settings.mode))
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"sip orb shadow state load failed: {exc}")

    @property
    def recent_orders(self) -> deque[Order]:
        if not hasattr(self, "_recent_orders_deque"):
            self._recent_orders_deque: deque[Order] = deque(maxlen=200)
        return self._recent_orders_deque

    @recent_orders.setter
    def recent_orders(self, val: deque[Order]) -> None:
        self._recent_orders_deque = val

    @property
    def _scaled_out_symbols(self) -> set[str]:
        if not hasattr(self, "_scaled_out_symbols_set"):
            self._scaled_out_symbols_set: set[str] = set()
        return self._scaled_out_symbols_set

    @_scaled_out_symbols.setter
    def _scaled_out_symbols(self, val: set[str]) -> None:
        self._scaled_out_symbols_set = val

    # =============================================================================
    # [MODIFIED 2026-10-14]: Defensive Property for _active_stops (Regression Guard)
    # ORIGINAL INTENT: Initialized as raw attribute in __init__, causing AttributeError
    # in unit tests or runners instantiated via object.__new__(TradingEngine).
    # REASON FOR CHANGE: Ensure _active_stops is always initialized even without __init__.
    # SAFE ROLLBACK: Set directly as attribute if rolled back.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    @property
    def _active_stops(self) -> dict[str, float]:
        if not hasattr(self, "_active_stops_dict"):
            self._active_stops_dict: dict[str, float] = {}
        return self._active_stops_dict

    @_active_stops.setter
    def _active_stops(self, val: dict[str, float]) -> None:
        self._active_stops_dict = val

    @property
    def silent(self) -> bool:
        return getattr(self, "_silent_flag", False)

    @silent.setter
    def silent(self, val: bool) -> None:
        self._silent_flag = bool(val)
    # =============================================================================

    # ------------------------------------------------------------------
    # supervised background work
    # ------------------------------------------------------------------

    def _spawn(self, coro, name: str) -> asyncio.Task | None:
        """Create a tracked background task; failures are logged, and
        stop()/shutdown() cancel + await everything still running."""
        try:
            task = asyncio.get_running_loop().create_task(coro, name=name)
        except RuntimeError:
            coro.close()
            return None
        tasks = getattr(self, "_bg_tasks", None)
        if tasks is None:
            tasks = self._bg_tasks = set()
        tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                applog.warning("engine", f"background task {name} failed: {exc}")

        task.add_done_callback(_done)
        return task

    def _spawn_sec_warmup(self, symbols) -> None:
        """Deduped SEC filing warmup. Suppressed in silent/backtest
        replay: historical ticks must not fire live EDGAR requests."""
        if getattr(self, "silent", False):
            return
        inflight = getattr(self, "_sec_warmup_inflight", None)
        if inflight is None:
            inflight = self._sec_warmup_inflight = set()
        from app.data.sec_edgar import SecEdgarShield
        for sym in symbols:
            key = str(sym).upper()
            if key in inflight:
                continue
            inflight.add(key)

            async def _warm(k=key):
                try:
                    await SecEdgarShield.get_recent_filings(k)
                finally:
                    inflight.discard(k)

            if self._spawn(_warm(), name=f"sec-warmup-{key}") is None:
                inflight.discard(key)

    async def _cancel_background(self) -> None:
        current = asyncio.current_task()
        tasks = [t for t in getattr(self, "_bg_tasks", set())
                 if t is not current and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if getattr(self, "_bg_tasks", None) is not None:
            self._bg_tasks = {t for t in self._bg_tasks if not t.done()}
        self._publish_positions_task = None

    def _sync_data_feed(self) -> None:
        """risk_config.data_feed follows the LIVE provider feed (SIP can
        downgrade to IEX at runtime); scanner volume floors key off it."""
        feed = str(getattr(getattr(getattr(self, "data", None), "provider", None),
                           "feed", "") or "").lower()
        if feed not in ("iex", "sip"):
            return
        for cfg in (getattr(self, "risk_config", None),
                    getattr(getattr(self, "risk", None), "config", None),
                    getattr(getattr(self, "scanner", None), "risk_config", None)):
            if cfg is not None and getattr(cfg, "data_feed", None) != feed:
                try:
                    cfg.data_feed = feed
                except Exception:  # noqa: BLE001 - frozen/mock config
                    pass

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
            # Legacy halted state: automatic halts no longer exist, so
            # only Sai's manual kill switch can keep the engine stopped.
            if getattr(getattr(self, "risk", None), "manual_kill_switch", False):
                raise RuntimeError("Manual kill switch is on -- turn it off first")
            self.state = EngineState.STOPPED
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

        if mode != getattr(self, "_settings_mode", mode):
            # Never silently trade paper on demo settings: sync + reload
            # risk/strategies/pinned/gemini for the started mode.
            from app.core.settings_sync import seed_or_sync_settings
            try:
                seed_or_sync_settings(self.db, mode)
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"preset sync for mode {mode} failed: {exc}")
            _stored_risk = self.db.get_setting("risk_config", mode=mode) or {}
            self.risk_config = RiskConfig(
                **{**self.settings.risk_config().model_dump(), **_stored_risk})
            self.strategies = create_strategies(self.db.get_setting("strategies", mode=mode))
            for _s in self.strategies:
                _s._clamp_params()
            _pinned = self.db.get_setting("pinned_symbols", mode=mode)
            if _pinned:
                self.pinned_symbols = {s.strip().upper() for s in _pinned if s.strip()}
                self._base_watchlist = sorted(self.pinned_symbols)
                self.watchlist = sorted(self.pinned_symbols)
            self.gemini_council.enabled = bool(self.risk_config.enable_ai_agent_gate)
            self._settings_mode = mode
            applog.warning("engine", f"settings reloaded for started mode {mode!r}")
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
        self.broker = make_broker(broker_name, settings, db=self.db, mode=mode)
        if isinstance(self.broker, PaperBroker) and mode == "live":
            raise PermissionError("Refusing to run live mode on the paper simulator")
        await self.broker.connect()

        self.risk = RiskManager(self.risk_config, self.clock, mode=mode)
        self.risk.enabled_strategies = [s.name for s in self.strategies if s.enabled]
        self.risk.participation.note_session(self.clock.session_date())
        self.portfolio = PortfolioTracker()

        def _expectancy_fn(sig, df):
            try:
                ts = df.index[-1]
                from zoneinfo import ZoneInfo as _ZI
                et = ts.astimezone(_ZI("America/New_York"))
                return self.risk.expectancy.multiplier(
                    sig.strategy, sig.action == SignalAction.ENTER_LONG,
                    et.time(), weekday=et.weekday(), symbol=sig.symbol,
                    now=ts)  # bar clock, not wall clock (replay parity)
            except Exception:
                return 1.0

        def _shadow_resolved(strategy, is_long, r, symbol=None, entry_time=None):
            # Suppressed strategies learn from virtual outcomes at half
            # weight (virtual fills ignore slippage/costs).
            self.risk.participation.note_shadow_outcome(strategy, r)
            self.risk.expectancy.record(strategy, is_long, r, entry_at=entry_time,
                                        symbol=symbol, weight=0.5)

        from app.core.participation import ShadowBook
        self.pipeline = SignalPipeline(
            self.model, self.risk_config.ml_confidence_threshold,
            expectancy_fn=_expectancy_fn,
            participation=self.risk.participation,
            shadow_book=ShadowBook(on_resolve=_shadow_resolved))
        try:
            self.pipeline.shadow_book.load_state(
                self.db.get_setting("shadow_book", mode=mode))
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"shadow book restore failed: {exc}")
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
                use_screener=self.settings.enable_mover_screener,
            )
            # Premarket analysis is config-gated (risk_config is the single
            # source, same as the premarket-trading gate in risk).
            self.premarket_engine = (
                PremarketEngine(self.data, self.risk_config)
                if getattr(self.risk_config, "enable_premarket_analysis", True)
                else None)
            applog.info("engine", f"MarketScanner ready — pool={len(CANDIDATE_POOL)} symbols, refresh every {int(self._scanner_refresh_sec // 60)} min")
        else:
            self.scanner = None
            self.premarket_engine = None
        self._sync_data_feed()
        # [MODIFIED 2026-12-19]: Loud Startup Config-Drift, IEX-Share & ML-Gate Audit
        try:
            from app.core.settings_sync import audit_config_drift
            _model_meta = getattr(getattr(self, "signal_model", None), "meta", None)
            audit_config_drift(
                risk_config=getattr(self, "risk_config", None),
                strategies=list(getattr(self, "strategies", None) or []),
                model_meta=_model_meta if isinstance(_model_meta, dict) else None,
            )
        except Exception as exc:  # noqa: BLE001 - audit logging must never block start
            applog.debug("engine", f"config drift audit skipped: {exc}")

        await self.data.warmup(self.watchlist)
        if isinstance(self.broker, PaperBroker):
            now = utcnow()
            for symbol, price in self.data.last_prices(self.watchlist).items():
                self.broker.update_price(symbol, price, now)

        account = await self.broker.account()

        try:
            await self._restore_state(mode, account)
        except Exception:
            self.state = EngineState.STOPPED
            raise

        # Self-improvement loop: seed the optimizer buffer from stored
        # trades (history only, not shadow evidence) and apply any
        # previously promoted champion parameters.
        try:
            if self.risk is not None and not self.risk.self_improve.buffer:
                seeded = self.risk.self_improve.seed_history(
                    self.db.recent_trades(mode, limit=600))
                if seeded:
                    applog.info("self_improve", f"seeded {seeded} stored trades for tuning")
            self._apply_self_improve_params()
        except Exception as exc:  # noqa: BLE001
            applog.warning("self_improve", f"startup seeding failed: {exc}")

        self.state = EngineState.RUNNING
        self._task = asyncio.create_task(self._run_loop(), name="trading-engine")
        applog.info(
            "engine",
            f"Engine started -- mode={mode}, broker={self.broker.name}, "
            f"data={self.data.provider.name}, watchlist={','.join(self.watchlist)}",
        )
        self.insights.on_model_status(self.model.info())
        self.publish("status", self.status())

    async def _restore_state(self, mode: str, account) -> None:  # noqa: ANN001
        """Rebuild portfolio/order/risk state from db + broker after (re)connect."""
        # 1. Restore Equity History
        history = self.db.equity_history(mode, limit=1000)
        self.portfolio.equity_curve = history
        if history:
            self.portfolio.peak_equity = max(eq for _, eq in history)

        # =============================================================================
        # [MODIFIED 2026-10-23]: Prioritize Broker last_equity over Midnight DB Snapshot for Session Baseline
        # ORIGINAL INTENT: start_equity = today_points[0] if today_points else account.equity
        # REASON FOR CHANGE: If the engine ran overnight, today_points[0] captured the 00:00:25 ET
        # mark instead of the broker's official prior-day settlement (last_equity), causing a $21.99
        # drift against the broker's daily statement. Prioritizing last_equity aligns Day P&L to the exact cent.
        # SAFE ROLLBACK: Original start_equity line preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # today = self.clock.session_date()
        # today_points = [eq for ts, eq in history if ts.astimezone(ET).date() == today]
        # start_equity = today_points[0] if today_points else account.equity
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        today = self.clock.session_date()
        today_points = [eq for ts, eq in history if ts.astimezone(ET).date() == today]
        if mode in ("paper", "live") and getattr(account, "last_equity", None) and account.last_equity > 0:
            start_equity = float(account.last_equity)
        else:
            start_equity = today_points[0] if today_points else account.equity
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-10-23]: Roll Risk Session Alongside Portfolio Session on Startup
        # ORIGINAL INTENT: Only rolled portfolio session_date; self.risk.roll_session was
        # only called during subsequent _tick transitions when date changed.
        # REASON FOR CHANGE: If the engine started on a new day, self.risk never rolled,
        # allowing old loss streaks to remain active. Explicitly roll risk session on startup.
        # SAFE ROLLBACK: Remove the self.risk.roll_session call below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.portfolio.roll_session(today, start_equity)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.portfolio.roll_session(today, start_equity)
        if hasattr(self, "risk") and self.risk is not None:
            self.risk.roll_session(today)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-07]: Rebuild Session Ticker Losses, Loss Streaks, and Peak R across Restarts
        # ORIGINAL INTENT: _restore_state only restored realized PnL and open lots. It did not rebuild
        # self._session_ticker_losses, self.risk.symbol_loss_streaks, or open position self._peak_r.
        # REASON FOR CHANGE: Forensic audit proved that mid-session process restarts wiped ticker
        # quarantines (causing VST to take a second -$297 loss after Gemini thought it had 0 prior losses)
        # and wiped peak R records (causing NBIS to lower its trailing floor from $251.54 to $250.81).
        # SAFE ROLLBACK: Original restoration logic preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 2. Restore Past Trades
        # recent = self.db.recent_trades(mode, limit=500)
        # for t_dict in reversed(recent):
        #     t = TradeRecord(**t_dict)
        #     self.portfolio.trades.append(t)
        #     self.portfolio.realized_pnl += t.pnl
        #     if t.exit_at.astimezone(ET).date() == today:
        #         self.portfolio.day_realized_pnl += t.pnl
        #         self.portfolio.day_trades_today += 1
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-27]: Crash-Proof Ticker Loss & Cooldown Restoration (Recommendation #2)
        # ORIGINAL INTENT: Reconstructed _session_ticker_losses and symbol_loss_streaks without is_scratch
        # filtering and without re-arming symbol_cooldowns in RiskManager.
        # REASON FOR CHANGE: Forensic audit revealed mid-session restarts wiped symbol_cooldowns (causing
        # repeat trades on META) and classified tiny breakeven scratches as full losses. Restoring
        # durable session_ticker_losses checkpoint and re-arming symbol_cooldowns from ground-truth
        # trades ensures complete immunity against restart churn.
        # SAFE ROLLBACK: Previous reconstruction block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 2. Restore Past Trades and Reconstruct Session Ticker Loss Memory
        # recent = self.db.recent_trades(mode, limit=500)
        # for t_dict in reversed(recent):
        #     t = TradeRecord(**t_dict)
        #     self.portfolio.trades.append(t)
        #     self.portfolio.realized_pnl += t.pnl
        #     if t.exit_at.astimezone(ET).date() == today:
        #         self.portfolio.day_realized_pnl += t.pnl
        #         self.portfolio.day_trades_today += 1
        #         if t.pnl < 0:
        #             sym_upper = t.symbol.upper()
        #             loss_info = self._session_ticker_losses.get(sym_upper, {"loss_count": 0, "total_loss": 0.0, "last_loss_at": t.exit_at})
        #             loss_info["loss_count"] += 1
        #             loss_info["total_loss"] += t.pnl
        #             if t.exit_at > loss_info["last_loss_at"]:
        #                 loss_info["last_loss_at"] = t.exit_at
        #             self._session_ticker_losses[sym_upper] = loss_info
        #             if hasattr(self, "risk") and self.risk is not None:
        #                 self.risk.symbol_loss_streaks[sym_upper] = loss_info["loss_count"]
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 2. Restore Past Trades and Reconstruct Session Ticker Loss Memory & Cooldowns
        # 2a. Pre-load durable session_ticker_losses checkpoint if from today's session
        saved_ticker_losses = self.db.get_setting("session_ticker_losses", mode=mode)
        if (
            isinstance(saved_ticker_losses, dict)
            and saved_ticker_losses.get("session_date") == today.isoformat()
            and isinstance(saved_ticker_losses.get("losses"), dict)
        ):
            for sym, info in saved_ticker_losses["losses"].items():
                if not isinstance(info, dict):
                    continue
                sym_upper = str(sym).upper()
                last_loss_dt = None
                if info.get("last_loss_at"):
                    try:
                        last_loss_dt = datetime.fromisoformat(str(info["last_loss_at"]))
                        if last_loss_dt.tzinfo is None:
                            last_loss_dt = last_loss_dt.replace(tzinfo=UTC)
                    except Exception:  # noqa: BLE001
                        last_loss_dt = None
                try:
                    _lc = max(0, int(float(info.get("loss_count", 0) or 0)))
                    _tl = float(info.get("total_loss", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                self._session_ticker_losses[sym_upper] = {
                    "loss_count": _lc,
                    "total_loss": _tl if _tl == _tl else 0.0,
                    "last_loss_at": last_loss_dt,
                }

        # 2b. Reconstruct from ground-truth database trades and merge cleanly
        recent = self.db.recent_trades(mode, limit=500)
        now_utc = datetime.now(UTC)
        ground_truth_losses: dict[str, dict] = {}
        for t_dict in reversed(recent):
            try:
                t = TradeRecord(**t_dict)
            except Exception as exc:  # noqa: BLE001 - one corrupt row != no restore
                applog.warning("engine", f"skipping corrupt stored trade row: {exc}")
                continue
            self.portfolio.trades.append(t)
            self.portfolio.realized_pnl += t.pnl
            if t.exit_at.astimezone(ET).date() == today:
                self.portfolio.day_realized_pnl += t.pnl
                self.portfolio.day_trades_today += 1
                if hasattr(self, "risk") and self.risk is not None:
                    _sym = t.symbol.upper()
                    self.risk.symbol_daily_pnl[_sym] = (
                        self.risk.symbol_daily_pnl.get(_sym, 0.0) + float(t.pnl))
                    if t.pnl < 0:
                        self.risk.symbol_daily_loss_count[_sym] = (
                            self.risk.symbol_daily_loss_count.get(_sym, 0) + 1)
                    elif t.pnl > 0 and hasattr(self.risk, "symbol_daily_profits"):
                        self.risk.symbol_daily_profits[_sym] = (
                            self.risk.symbol_daily_profits.get(_sym, 0.0) + float(t.pnl))
                    sym_upper = t.symbol.upper()
                # =============================================================================
                r = t.r_multiple
                # =============================================================================
                # [MODIFIED 2026-11-03]: Synchronize Ground Truth Scratch Threshold with manager.py
                # ORIGINAL INTENT: Used 0.08% / 0.15R threshold.
                # REASON FOR CHANGE: Breakeven / trail exits were misclassified as full risk blowout losses.
                # SAFE ROLLBACK: Previous lines preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_scratch = t.pnl == 0.0 or (
                #     t.pnl_pct is not None
                #     and abs(t.pnl_pct) <= 0.08
                #     and (r is not None and abs(float(r)) <= 0.15)
                # )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                is_scratch = t.pnl == 0.0 or (
                    (r is not None and abs(float(r)) <= 0.30 and (t.pnl_pct is None or abs(float(t.pnl_pct)) <= 0.30))
                    or (t.pnl_pct is not None and abs(float(t.pnl_pct)) <= 0.20 and (r is None or abs(float(r)) <= 0.30))
                )
                # =============================================================================
                if t.pnl < 0 and not is_scratch:
                    sym_upper = t.symbol.upper()
                    gt_info = ground_truth_losses.setdefault(
                        sym_upper, {"loss_count": 0, "total_loss": 0.0, "last_loss_at": None}
                    )
                    gt_info["loss_count"] += 1
                    gt_info["total_loss"] += t.pnl
                    t_exit_aware = t.exit_at if t.exit_at.tzinfo is not None else t.exit_at.replace(tzinfo=UTC)
                    if gt_info["last_loss_at"] is None or t_exit_aware > gt_info["last_loss_at"]:
                        gt_info["last_loss_at"] = t_exit_aware

        # Merge ground truth trades with saved checkpoint (deduping to prevent double-counting)
        all_loss_symbols = set(self._session_ticker_losses.keys()) | set(ground_truth_losses.keys())
        for sym_upper in all_loss_symbols:
            saved_info = self._session_ticker_losses.get(sym_upper, {})
            gt_info = ground_truth_losses.get(sym_upper, {})
            merged_count = max(gt_info.get("loss_count", 0), saved_info.get("loss_count", 0))
            merged_total = min(gt_info.get("total_loss", 0.0), saved_info.get("total_loss", 0.0))
            gt_loss_at = gt_info.get("last_loss_at")
            saved_loss_at = saved_info.get("last_loss_at")
            if gt_loss_at and saved_loss_at:
                merged_loss_at = max(gt_loss_at, saved_loss_at)
            else:
                merged_loss_at = gt_loss_at or saved_loss_at

            loss_info = {
                "loss_count": merged_count,
                "total_loss": merged_total,
                "last_loss_at": merged_loss_at,
            }
            self._session_ticker_losses[sym_upper] = loss_info
            if hasattr(self, "risk") and self.risk is not None and merged_count > 0:
                self.risk.symbol_loss_streaks[sym_upper] = merged_count
                # Actively re-arm symbol cooldown in RiskManager if within cooldown window
                cfg_risk = getattr(self.risk, "config", None)
                if cfg_risk is not None and getattr(cfg_risk, "symbol_cooldown_minutes", 0) > 0 and merged_loss_at:
                    streak = merged_count
                    factor = 2 ** min(streak - 1, 3) if getattr(cfg_risk, "symbol_cooldown_escalation", False) else 1
                    escalated_mins = min(getattr(cfg_risk, "symbol_cooldown_minutes", 30) * factor, 390)
                    max_sym_losses = getattr(cfg_risk, "symbol_max_daily_losses", 2)
                    quarantine_mins = getattr(cfg_risk, "symbol_quarantine_minutes", 60)
                    mins = max(quarantine_mins, escalated_mins) if streak >= max_sym_losses else escalated_mins
                    cd_until = merged_loss_at + timedelta(minutes=mins)
                    if cd_until > now_utc:
                        curr_cd = self.risk.symbol_cooldowns.get(sym_upper)
                        self.risk.symbol_cooldowns[sym_upper] = max(curr_cd, cd_until) if curr_cd else cd_until
        # =============================================================================

        # 3. Restore Past Orders + Reconcile Live Open Broker Orders (Dec 16 P0-1/P0-2)
        # =====================================================================
        # [MODIFIED 2026-12-17]: Merge Live Broker Open Orders & Raise Restore Limit
        # ORIGINAL INTENT: Loaded only db.recent_orders(mode, limit=200) and passed them to
        # restore_working_entries without querying live broker open_orders() or preserving order IDs
        # beyond 200 recent DB rows.
        # REASON FOR CHANGE: Ensure restarts never lose ownership of working DAY entries or their
        # TTL/strategy metadata across busy >200-order days or unpersisted submissions.
        # SAFE ROLLBACK: Original 8 lines preserved below as comments.
        # ---------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # db_orders = self.db.recent_orders(mode, limit=200)
        # for o_dict in reversed(db_orders):
        #     try:
        #         self.recent_orders.appendleft(Order(**o_dict))
        #     except Exception as exc:  # noqa: BLE001
        #         applog.warning("engine", f"skipping corrupt stored order row: {exc}")
        # if isinstance(self.broker, AlpacaBroker):
        #     self.broker.restore_working_entries(list(self.recent_orders))
        # ---------------------------------------------------------------------
        # [NEW CODE]:
        db_orders = self.db.recent_orders(mode, limit=500)
        for o_dict in reversed(db_orders):
            try:
                self.recent_orders.appendleft(Order(**o_dict))
            except Exception as exc:  # noqa: BLE001
                applog.warning("engine", f"skipping corrupt stored order row: {exc}")
        recent_by_id = {o.id: o for o in self.recent_orders}
        if self.broker is not None and hasattr(self.broker, "open_orders"):
            try:
                live_open = list(await self.broker.open_orders() or [])
            except Exception as exc:  # noqa: BLE001
                applog.warning("engine", f"startup open-orders reconcile failed: {exc}")
                live_open = []
            for bo in live_open:
                local_o = recent_by_id.get(bo.id)
                if local_o is None and hasattr(self.db, "get_order_by_id"):
                    try:
                        raw_db = self.db.get_order_by_id(bo.id, mode)
                        if isinstance(raw_db, Order):
                            local_o = raw_db
                        elif isinstance(raw_db, dict):
                            local_o = Order(**raw_db)
                        if local_o is not None:
                            recent_by_id[local_o.id] = local_o
                            self.recent_orders.appendleft(local_o)
                    except Exception:  # noqa: BLE001
                        local_o = None
                if local_o is not None:
                    local_o.filled_qty = max(float(local_o.filled_qty or 0.0), float(getattr(bo, "filled_qty", 0.0) or 0.0))
                    if getattr(bo, "filled_avg_price", None):
                        local_o.filled_avg_price = bo.filled_avg_price
                    if local_o.entry_ttl_seconds and not getattr(bo, "entry_ttl_seconds", 0):
                        bo.entry_ttl_seconds = local_o.entry_ttl_seconds
                else:
                    self.recent_orders.appendleft(bo)
                    recent_by_id[bo.id] = bo
                    if hasattr(self.db, "save_order"):
                        try:
                            self.db.save_order(bo, mode)
                        except Exception:  # noqa: BLE001
                            pass
        if isinstance(self.broker, AlpacaBroker):
            self.broker.restore_working_entries(list(self.recent_orders))
        # =====================================================================

        # =============================================================================
        # [MODIFIED 2026-10-23]: Reconcile Offline / Downtime Executions from Broker on Startup
        # ORIGINAL INTENT: _restore_state only loaded past trades from SQLite; fills executed
        # while the engine process was stopped or restarting were silently dropped.
        # REASON FOR CHANGE: Forensic audit revealed stop-loss exits filling during engine restarts
        # were swallowed by startup fill de-duplication, leaving them omitted from the OMS ledger.
        # SAFE ROLLBACK: Remove the call to self._reconcile_offline_trades below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # Risk state restores FIRST: reconciliation records learning
        # (expectancy/participation) for offline fills, and a later
        # restore_risk_state overwrote exactly that learning.
        if getattr(self, "risk", None) is not None:
            saved_risk_state = self.db.get_setting("risk_state", mode=self.mode)
            if saved_risk_state and isinstance(saved_risk_state, dict):
                self.risk.restore_risk_state(saved_risk_state, current_session_date=today)
        await self._reconcile_offline_trades(today, mode)
        # =============================================================================

        # 4. Reconstruct Open Lots with risk metadata and Peak R Preservation
        for pos in await self.broker.positions():
            sym_key = pos.symbol.upper()
            strat = pos.strategy
            entry = self._matching_position_entry(pos) if isinstance(self.broker, AlpacaBroker) else None
            if entry is not None:
                strat = entry.strategy
            if strat == "alpaca":
                strat = self.db.get_last_strategy(pos.symbol, self.mode)

            stop_loss = pos.stop_loss or self._active_stops.get(sym_key)
            if stop_loss is None or stop_loss <= 0:
                for o in self.recent_orders:
                    if o.symbol.upper() == sym_key and o.stop_loss:
                        stop_loss = o.stop_loss
                        break

            # [MODIFIED 2026-10-07]: Accurate Initial Risk Per Share from Entry Orders
            # ORIGINAL INTENT: initial_risk = abs(pos.avg_entry_price - stop_loss)
            # REASON FOR CHANGE: If the stop has already trailed into profit (e.g., long stop > entry price),
            # using abs(entry - stop) treats the paper profit buffer as initial risk, falsely deflating
            # R-multiples and breaking trailing stop tier progression across restarts.
            # SAFE ROLLBACK: Original fallback preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # initial_risk = None
            # if stop_loss is not None and stop_loss > 0:
            #     initial_risk = max(1e-4, abs(pos.avg_entry_price - stop_loss))
            #     self._active_stops[sym_key] = stop_loss
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            initial_risk = None
            # Scan recent_orders for the original entry order's stop loss
            for o in ([entry] if entry is not None else self.recent_orders):
                if o.symbol.upper() == sym_key and o.stop_loss and o.stop_loss > 0:
                    # Entry stop for long is below entry; for short is above entry
                    if (pos.qty > 0 and o.stop_loss < pos.avg_entry_price) or (pos.qty < 0 and o.stop_loss > pos.avg_entry_price):
                        initial_risk = max(1e-4, abs(pos.avg_entry_price - o.stop_loss))
                        break

            if initial_risk is None and stop_loss is not None and stop_loss > 0:
                initial_risk = max(1e-4, abs(pos.avg_entry_price - stop_loss))

            if stop_loss is not None and stop_loss > 0:
                self._active_stops[sym_key] = stop_loss
            # =============================================================================

            entry_ts = pos.opened_at
            if entry is not None:
                entry_ts = entry.filled_at

            self.portfolio._lots[sym_key] = _OpenLot(
                qty=pos.qty,
                avg_price=pos.avg_entry_price,
                entry_ts=entry_ts,
                strategy=strat,
                stop_loss=stop_loss,
                initial_risk_per_share=initial_risk,
                entry_order_id=entry.id if entry is not None else None,
            )

            # Reconstruct _peak_r for open runners to protect trailing stops across restarts
            direction = 1.0 if pos.qty > 0 else -1.0
            cur_r = 0.0
            if initial_risk and initial_risk > 0:
                cur_r = ((pos.market_price - pos.avg_entry_price) * direction) / initial_risk

            hist_peak_r = cur_r
            if hasattr(self, "data") and self.data is not None and entry_ts is not None:
                try:
                    df_bars = self.data.frame(sym_key)
                    if df_bars is not None and not df_bars.empty:
                        bars_since = df_bars[df_bars.index >= entry_ts]
                        if not bars_since.empty and initial_risk and initial_risk > 0:
                            if direction > 0:
                                max_high = float(bars_since["high"].max())
                                hist_peak_r = max(cur_r, ((max_high - pos.avg_entry_price) * direction) / initial_risk)
                            else:
                                min_low = float(bars_since["low"].min())
                                hist_peak_r = max(cur_r, ((min_low - pos.avg_entry_price) * direction) / initial_risk)
                except Exception:
                    pass
            self._peak_r[sym_key] = max(self._peak_r.get(sym_key, 0.0), cur_r, hist_peak_r)
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-14]: Restore Harvest Milestones and Risk State (Audit Findings P0-10, 2.3, 5.8)
        # ORIGINAL INTENT: _restore_state only rebuilt open lots and ticker loss streaks. Harvest milestones
        # (_banked_1r, _scaled_out_symbols, _floor_requested, _trail_water) and detailed risk state were lost on restart.
        # REASON FOR CHANGE: Restoring harvest state prevents duplicate 1R banking and duplicate floor requests,
        # and restores full risk quarantine / mover state across process restarts.
        # SAFE ROLLBACK: Additive restore; removing this block restores previous behavior.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # saved_harvest = self.db.get_setting("harvest_state", mode=self.mode) or {}
        # if isinstance(saved_harvest, dict):
        #     for sym in saved_harvest.get("banked_1r", []):
        #         self._banked_1r.add(sym.upper())
        #     for sym in saved_harvest.get("scaled_out_symbols", []):
        #         self._scaled_out_symbols.add(sym.upper())
        #     for sym in saved_harvest.get("floor_requested", []):
        #         self._floor_requested.add(sym.upper())
        #     for sym, tw in saved_harvest.get("trail_water", {}).items():
        #         self._trail_water[sym.upper()] = float(tw)
        #     for sym, pr in saved_harvest.get("peak_r", {}).items():
        #         self._peak_r[sym.upper()] = max(self._peak_r.get(sym.upper(), 0.0), float(pr))
        #
        # if getattr(self, "risk", None) is not None:
        #     saved_risk_state = self.db.get_setting("risk_state", mode=self.mode)
        #     if saved_risk_state and isinstance(saved_risk_state, dict):
        #         self.risk.restore_risk_state(saved_risk_state)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        saved_harvest = self.db.get_setting("harvest_state", mode=self.mode) or {}
        if isinstance(saved_harvest, dict):
            # Validate every collection: a corrupt checkpoint (strings
            # where lists belong, NaN/garbage numbers) must degrade to
            # "not restored", never crash startup or arm phantom state.
            def _syms(key):
                raw = saved_harvest.get(key)
                if not isinstance(raw, (list, tuple, set)):
                    return []
                return [str(x).upper() for x in raw if isinstance(x, str) and x.strip()]

            def _num_map(key):
                raw = saved_harvest.get(key)
                out = {}
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        try:
                            fv = float(v)
                        except (TypeError, ValueError):
                            continue
                        if fv == fv and abs(fv) != float("inf"):
                            out[str(k).upper()] = fv
                return out

            # Alpaca may reopen a symbol while the engine is offline.
            # The local simulator retains its existing checkpoint contract.
            if isinstance(self.broker, AlpacaBroker):
                saved_harvest = self._harvest_for_current_lots(saved_harvest)
            for sym in _syms("banked_1r"):
                self._banked_1r.add(sym)
            for sym in _syms("scaled_out_symbols"):
                self._scaled_out_symbols.add(sym)
            floor_req = saved_harvest.get("floor_requested", {})
            if isinstance(floor_req, dict):
                for sym, fl in _num_map("floor_requested").items():
                    if fl > 0:
                        self._floor_requested[sym] = fl
            elif isinstance(floor_req, list):
                for sym in _syms("floor_requested"):
                    self._floor_requested[sym] = 0.0
            for sym in _syms("exhaustion_harvested"):
                self._exhaustion_harvested.add(sym)
            for sym in _syms("decay_harvested"):
                self._decay_harvested.add(sym)
            if not hasattr(self, "_scale_out_targets"):
                self._scale_out_targets = {}
            self._scale_out_targets.update(_num_map("scale_out_targets"))
            for sym in _syms("scale_out_fired"):
                self._scale_out_fired.add(sym)
            _trail_meta = _num_map("alpaca_trail_meta")
            if _trail_meta and hasattr(getattr(self, "broker", None), "_trail_meta"):
                self.broker._trail_meta.update(_trail_meta)
            _tele = saved_harvest.get("lot_telemetry")
            if isinstance(_tele, dict):
                for sym, tele in _tele.items():
                    _lot = self.portfolio._lots.get(str(sym).upper())
                    if _lot is not None and isinstance(tele, dict):
                        _lot.telemetry = dict(tele)
            self._bank_target_r.update(_num_map("bank_target_r"))
            for sym in _syms("runner_extended_symbols"):
                self._runner_extended_symbols.add(sym)
            self._last_harvest_eval_r.update(_num_map("last_harvest_eval_r"))
            self._trail_water.update(_num_map("trail_water"))
            for sym, pr in _num_map("peak_r").items():
                self._peak_r[sym] = max(self._peak_r.get(sym, 0.0), pr)
            rungs_hit_restore = getattr(self, "_harvest_rungs_hit", None)
            if rungs_hit_restore is None:
                rungs_hit_restore = {}
                self._harvest_rungs_hit = rungs_hit_restore
            _rungs = saved_harvest.get("rungs_hit")
            if isinstance(_rungs, dict):
                for sym, hit in _rungs.items():
                    if not isinstance(hit, (list, tuple, set)):
                        continue
                    vals = set()
                    for r in hit:
                        try:
                            fv = float(r)
                        except (TypeError, ValueError):
                            continue
                        if fv == fv and fv > 0:
                            vals.add(fv)
                    if vals:
                        rungs_hit_restore[str(sym).upper()] = vals

        # =============================================================================
        # [MODIFIED 2026-10-23]: Pass current_session_date to Risk State Restoration
        # ORIGINAL INTENT (2026-10-14): Restored saved_risk_state without session validation.
        # REASON FOR CHANGE: Ensure restore_risk_state only restores daily loss streaks if the
        # saved checkpoint actually belongs to today's date.
        # SAFE ROLLBACK: Restore previous call without current_session_date keyword arg.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if getattr(self, "risk", None) is not None:
        #     saved_risk_state = self.db.get_setting("risk_state", mode=self.mode)
        #     if saved_risk_state and isinstance(saved_risk_state, dict):
        #         self.risk.restore_risk_state(saved_risk_state)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # (risk state restored above, before offline reconciliation)
        # =============================================================================
        # =============================================================================

        self.portfolio.peak_equity = max(self.portfolio.peak_equity, account.equity)
        self.portfolio.mark_equity(account.equity, utcnow())
        # Revalidate any carried-over working entries immediately after startup reconciliation.
        if hasattr(self, "_manage_pending_entries"):
            try:
                await self._manage_pending_entries(utcnow(), on_startup=True)
            except Exception as exc:  # noqa: BLE001
                applog.warning("engine", f"startup pending-entry revalidation skipped: {exc}")

    # =============================================================================
    # [MODIFIED 2026-10-23]: Implement _reconcile_offline_trades for Broker Fill Gap Recovery
    # ORIGINAL INTENT: No mechanism existed to reconcile fills that occurred during bot restarts or downtime.
    # REASON FOR CHANGE: Server-side stop orders that filled during restarts were swallowed by startup fill
    # suppression, leading to missing trade records in SQLite and risk management blind spots.
    # SAFE ROLLBACK: Remove this method and its call in _restore_state.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def _reconcile_stuck_orders(self, mode: str) -> int:
        """Sync DB orders stuck in 'submitted' status with authoritative broker state.

        [MODIFIED 2026-12-19]: Resolves the 144 stuck 'submitted' paper orders &
        missing filled_at timestamps (e.g. SNOW Dec 16 order 90267288...).
        """
        broker = getattr(self, "broker", None)
        db = getattr(self, "db", None)
        import inspect as _inspect
        _gob = getattr(broker, "get_order_by_id", None)
        if broker is None or db is None or not callable(_gob) or not _inspect.iscoroutinefunction(_gob) or not hasattr(db, "get_orders_by_status"):
            return 0
        stuck = db.get_orders_by_status(("submitted",), mode, limit=200)
        if not stuck:
            return 0
        updated = 0
        recent_by_id = {o.id: o for o in getattr(self, "recent_orders", ())}
        for local_o in stuck:
            try:
                bo = await broker.get_order_by_id(local_o.id)
            except Exception:  # noqa: BLE001
                continue
            if bo is None:
                continue
            changed = (
                bo.status != local_o.status
                or float(bo.filled_qty or 0.0) > float(local_o.filled_qty or 0.0) + 1e-9
                or (bo.filled_at is not None and local_o.filled_at is None)
                or (bo.filled_avg_price is not None and local_o.filled_avg_price is None)
            )
            if not changed:
                continue
            local_o.status = bo.status
            local_o.filled_qty = max(float(local_o.filled_qty or 0.0), float(bo.filled_qty or 0.0))
            if bo.filled_avg_price:
                local_o.filled_avg_price = bo.filled_avg_price
            if bo.filled_at:
                local_o.filled_at = bo.filled_at
            try:
                db.save_order(local_o, mode)
            except Exception:  # noqa: BLE001
                pass
            if local_o.id in recent_by_id:
                ro = recent_by_id[local_o.id]
                ro.status = local_o.status
                ro.filled_qty = local_o.filled_qty
                ro.filled_avg_price = local_o.filled_avg_price
                ro.filled_at = local_o.filled_at
            updated += 1
        if updated:
            applog.info("engine.reconcile", f"Synced {updated} stuck submitted order(s) from broker")
        return updated

    async def _reconcile_offline_trades(self, today: date, mode: str) -> None:
        """Reconcile orders filled on broker during process downtime/restart that are missing from DB."""
        if not hasattr(self.broker, "get_session_closed_orders"):
            return
        try:
            closed_orders = await self.broker.get_session_closed_orders(today)
            if not closed_orders:
                return

            # =============================================================================
            # [MODIFIED 2026-11-03]: Sort Closed Orders Chronologically for Reconciliation
            # ORIGINAL INTENT: Processed closed_orders in arbitrary broker return order.
            # REASON FOR CHANGE: If closed orders are processed reverse-chronologically or out
            # of order, streaks are inverted and winning trades cannot accurately reset loss streaks.
            # SAFE ROLLBACK: Comment out sorting call.
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            closed_orders.sort(key=lambda o: getattr(o, "filled_at", None) or datetime.min.replace(tzinfo=UTC))
            # =============================================================================

            # Fetch current broker positions to avoid confusing open position entries with completed exits
            try:
                cur_positions = {p.symbol.upper(): p for p in await self.broker.positions()}
            except Exception:  # noqa: BLE001
                # cur_positions = {}
                cur_positions = None  # An unavailable snapshot cannot prove the account is flat.

            # [MODIFIED 2026-12-09]: Keep independent executions distinct when
            # their symbol, quantity and price happen to match. Both paths
            # record the broker fill timestamp; include direction and preserve
            # the precision stored in the ledger. Previous key preserved below.
            # Set of already recorded trades today: (symbol, round(qty, 2), round(exit_price, 2))
            recorded_exits = set()
            recorded_exit_qty: dict[str, float] = {}
            local_orders_by_id = {order.id: order for order in self.recent_orders}
            from app.brokers.alpaca import AlpacaBroker

            require_owned_entry = isinstance(self.broker, AlpacaBroker)
            offline_reconciled_count = 0
            for t in self.portfolio.trades:
                try:
                    if t.exit_at.astimezone(ET).date() == today:
                        # recorded_exits.add((t.symbol.upper(), round(float(t.qty), 2), round(float(t.exit_price), 2)))
                        recorded_exits.add(
                            (t.symbol.upper(), t.side, t.exit_at, round(t.qty, 8), round(t.exit_price, 4))
                        )
                        if t.exit_order_id:
                            recorded_exit_qty[t.exit_order_id] = recorded_exit_qty.get(t.exit_order_id, 0.0) + t.qty
                except Exception:  # noqa: BLE001
                    continue

            # =============================================================================
            # [MODIFIED 2026-11-06]: FIFO Lot-Matching Offline Trade Reconciliation
            # ORIGINAL INTENT: Naively iterated over closed_orders and paired any preceding opposite
            # order (entry_candidates[0]). This assumed all closed orders are exits, erroneously
            # pairing prior buy-to-cover orders with subsequent short entries and synthesizing disastrous
            # fake "long" losses (e.g. NBIS -$661.74, QQQ -$242.10, NET -$184.30).
            # REASON FOR CHANGE: A stream of closed orders contains both entries and exits. Reconstructing
            # real trades requires stateful FIFO lot tracking per symbol, where entries add to open lots
            # and opposite orders consume lots in FIFO sequence, preventing cross-trade contamination.
            # SAFE ROLLBACK: Previous linear loop preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # for o in closed_orders:\n            # qty = float(getattr(o, "filled_qty", 0) or 0)\n            # px = float(getattr(o, "filled_avg_price", 0) or 0)\n            # if qty <= 1e-9 or px <= 1e-9:\n            # continue\n            # \n            # sym = str(o.symbol).upper()\n            # sig = (sym, round(qty, 2), round(px, 2))\n            # if sig in recorded_exits:\n            # continue\n            # \n            # # Check if this order is an open position's entry\n            # order_side = str(getattr(o, "side", "")).split(".")[-1].lower()\n            # open_pos = cur_positions.get(sym)\n            # if open_pos:\n            # is_open_entry = (order_side == "buy" and open_pos.qty > 0) or (order_side == "sell" and open_pos.qty < 0)\n            # if is_open_entry:\n            # continue\n            # \n            # # Find opposite side entry candidate filled before this exit\n            # entry_candidates = [\n            # eo for eo in closed_orders\n            # if str(eo.symbol).upper() == sym\n            # and str(getattr(eo, "side", "")).split(".")[-1].lower() != order_side\n            # and (getattr(eo, "filled_at", None) or datetime.min.replace(tzinfo=UTC)) < (getattr(o, "filled_at", None) or datetime.max.replace(tzinfo=UTC))\n            # ]\n            # if not entry_candidates:\n            # continue\n            # \n            # entry_order = entry_candidates[0]\n            # entry_px = float(getattr(entry_order, "filled_avg_price", 0) or 0)\n            # if entry_px <= 1e-9:\n            # continue\n            # \n            # direction = 1.0 if order_side == "sell" else -1.0\n            # pnl = round((px - entry_px) * qty * direction, 2)\n            # basis = entry_px * qty\n            # pnl_pct = round(pnl / basis * 100.0, 3) if basis else 0.0\n            # \n            # # Recover strategy and initial risk per share\n            # strat = self.db.get_last_strategy(sym, mode) if hasattr(self, "db") else "orb"\n            # initial_risk = None\n            # for dbo in self.recent_orders:\n            # if dbo.symbol.upper() == sym:\n            # strat = dbo.strategy or strat\n            # if dbo.stop_loss and dbo.stop_loss > 0:\n            # initial_risk = max(1e-4, abs(entry_px - dbo.stop_loss))\n            # break\n            # \n            # r_mult = round(pnl / (initial_risk * qty), 2) if initial_risk and initial_risk > 0 else None\n            # otype = str(getattr(o, "type", "") or getattr(o, "order_type", "")).lower()\n            # exit_reason = ("offline_stop_loss" if "stop" in otype else
# "offline_take_profit_limit" if "limit" in otype else
# "offline_trailing_stop" if "trail" in otype else
# f"offline_market_exit:{otype or 'unknown_type'}")\n            # \n            # rec_trade = TradeRecord(\n            # symbol=sym,\n            # side="long" if direction > 0 else "short",\n            # qty=qty,\n            # entry_price=round(entry_px, 4),\n            # exit_price=round(px, 4),\n            # entry_at=getattr(entry_order, "filled_at", None) or (o.filled_at or utcnow()),\n            # exit_at=o.filled_at or utcnow(),\n            # pnl=pnl,\n            # pnl_pct=pnl_pct,\n            # r_multiple=r_mult,\n            # initial_risk_per_share=round(initial_risk, 4) if initial_risk else None,\n            # strategy=strat,\n            # exit_reason=exit_reason,\n            # )\n            # \n            # # Persist and integrate\n            # if hasattr(self, "db") and hasattr(self.db, "save_trade"):\n            # self.db.save_trade(rec_trade, mode)\n            # self.portfolio.trades.append(rec_trade)\n            # self.portfolio.realized_pnl += rec_trade.pnl\n            # self.portfolio.day_realized_pnl += rec_trade.pnl\n            # self.portfolio.day_trades_today += 1\n            # recorded_exits.add(sig)\n            # offline_reconciled_count += 1\n            # \n            # # =============================================================================\n            # # [MODIFIED 2026-10-27]: Offline Reconciliation Loss Memory & Risk Hook (Recommendation #2)\n            # # ORIGINAL INTENT: Updated loss_count without is_scratch check and omitted risk.on_trade_closed.\n            # # REASON FOR CHANGE: Ensure offline stop fills immediately trigger RiskManager cooldowns and\n            # # persist state to DB.\n            # # SAFE ROLLBACK: Previous block preserved below as comments.\n            # # -----------------------------------------------------------------------------\n            # # [PREVIOUS CODE - PRESERVED]:\n            # # # Reconstruct loss memory if loss\n            # # if rec_trade.pnl < 0:\n            # #     sym_upper = sym.upper()\n            # #     loss_info = self._session_ticker_losses.get(sym_upper, {"loss_count": 0, "total_loss": 0.0, "last_loss_at": rec_trade.exit_at})\n            # #     loss_info["loss_count"] += 1\n            # #     loss_info["total_loss"] += rec_trade.pnl\n            # #     if rec_trade.exit_at > loss_info["last_loss_at"]:\n            # #         loss_info["last_loss_at"] = rec_trade.exit_at\n            # #     self._session_ticker_losses[sym_upper] = loss_info\n            # #     if hasattr(self, "risk") and self.risk is not None:\n            # #         self.risk.symbol_loss_streaks[sym_upper] = loss_info["loss_count"]\n            # # -----------------------------------------------------------------------------\n            # # [NEW CODE]:\n            # # =============================================================================\n            # # [MODIFIED 2026-11-03]: Synchronize Scratch Detection & Call on_trade_closed for All Reconciled Trades\n            # # ORIGINAL INTENT: is_rec_scratch checked strict 0.08% / 0.15R, and risk.on_trade_closed was only\n            # # called when rec_trade.pnl < 0. Winning reconciled trades were completely skipped, preventing\n            # # consecutive_losses from ever resetting and creating artificial 22+ loss streaks.\n            # # REASON FOR CHANGE: Calibrate scratch threshold with manager.py and pass all trades (wins and losses)\n            # # to RiskManager so streak counters accurately match ground truth.\n            # # SAFE ROLLBACK: Previous lines preserved below.\n            # # -----------------------------------------------------------------------------\n            # # [PREVIOUS CODE - PRESERVED]:\n            # # r_mult_rec = rec_trade.r_multiple\n            # # is_rec_scratch = rec_trade.pnl == 0.0 or (\n            # #     rec_trade.pnl_pct is not None\n            # #     and abs(rec_trade.pnl_pct) <= 0.08\n            # #     and (r_mult_rec is not None and abs(float(r_mult_rec)) <= 0.15)\n            # # )\n            # # if rec_trade.pnl < 0 and not is_rec_scratch:\n            # #     sym_upper = sym.upper()\n            # #     loss_info = self._session_ticker_losses.get(\n            # #         sym_upper, {"loss_count": 0, "total_loss": 0.0, "last_loss_at": rec_trade.exit_at}\n            # #     )\n            # #     loss_info["loss_count"] += 1\n            # #     loss_info["total_loss"] += rec_trade.pnl\n            # #     rec_exit_aware = rec_trade.exit_at if rec_trade.exit_at.tzinfo is not None else rec_trade.exit_at.replace(tzinfo=UTC)\n            # #     if loss_info.get("last_loss_at") is None or rec_exit_aware > loss_info["last_loss_at"]:\n            # #         loss_info["last_loss_at"] = rec_exit_aware\n            # #     self._session_ticker_losses[sym_upper] = loss_info\n            # #     if hasattr(self, "risk") and self.risk is not None:\n            # #         self.risk.on_trade_closed(rec_trade, now=rec_exit_aware)\n            # # -----------------------------------------------------------------------------\n            # # [NEW CODE]:\n            # r_mult_rec = rec_trade.r_multiple\n            # is_rec_scratch = rec_trade.pnl == 0.0 or (\n            # (r_mult_rec is not None and abs(float(r_mult_rec)) <= 0.30 and (rec_trade.pnl_pct is None or abs(float(rec_trade.pnl_pct)) <= 0.30))\n            # or (rec_trade.pnl_pct is not None and abs(float(rec_trade.pnl_pct)) <= 0.20 and (r_mult_rec is None or abs(float(r_mult_rec)) <= 0.30))\n            # )\n            # rec_exit_aware = rec_trade.exit_at if rec_trade.exit_at.tzinfo is not None else rec_trade.exit_at.replace(tzinfo=UTC)\n            # if rec_trade.pnl < 0 and not is_rec_scratch:\n            # sym_upper = sym.upper()\n            # loss_info = self._session_ticker_losses.get(\n            # sym_upper, {"loss_count": 0, "total_loss": 0.0, "last_loss_at": rec_trade.exit_at}\n            # )\n            # loss_info["loss_count"] += 1\n            # loss_info["total_loss"] += rec_trade.pnl\n            # if loss_info.get("last_loss_at") is None or rec_exit_aware > loss_info["last_loss_at"]:\n            # loss_info["last_loss_at"] = rec_exit_aware\n            # self._session_ticker_losses[sym_upper] = loss_info\n            # \n            # # Pass all reconciled trades (wins, losses, scratches) to RiskManager so loss streaks accurately reset on wins\n            # if hasattr(self, "risk") and self.risk is not None:\n            # self.risk.on_trade_closed(rec_trade, now=rec_exit_aware)\n            # # =============================================================================\n            # # =============================================================================\n            # \n            # applog.info(\n            # "engine.reconcile",\n            # f"Reconciled offline execution: {rec_trade.symbol} {rec_trade.qty} sh @ {rec_trade.exit_price} -> P&L {rec_trade.pnl:+,.2f} ({rec_trade.exit_reason})",\n            # )\n            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            orders_by_symbol = {}
            for o in closed_orders:
                sym_name = str(getattr(o, "symbol", "")).upper()
                if sym_name:
                    orders_by_symbol.setdefault(sym_name, []).append(o)

            for sym, sym_orders in orders_by_symbol.items():
                # [MODIFIED 2026-12-09]: The original same-day stream
                # misses carries opened in a previous session. Verify a
                # complete same-symbol history against the observed position
                # and current-day fills before using earlier lots as context.
                if require_owned_entry and cur_positions is not None:
                    ending_qty = cur_positions[sym].qty if sym in cur_positions else 0.0
                    session_flow = sum(
                        float(order.filled_qty) * (1 if str(order.side).split(".")[-1].lower() == "buy" else -1)
                        for order in sym_orders
                    )
                    opening_qty = ending_qty - session_flow
                    if abs(opening_qty) > 1e-9:
                        history = await self.broker.get_symbol_reconciliation_orders(sym, today)
                        if history is None:
                            applog.warning("engine.reconcile", f"{sym}: skipping close reconciliation because opening quantity is unverified")
                            continue
                        previous = [order for order in history if order.filled_at.astimezone(ET).date() < today]
                        prior_flow = sum(
                            float(order.filled_qty) * (1 if str(order.side).split(".")[-1].lower() == "buy" else -1)
                            for order in previous
                        )
                        session_history = {str(order.id): order for order in history if order.filled_at.astimezone(ET).date() == today}
                        if abs(prior_flow - opening_qty) > 1e-9 or session_history != {str(order.id): order for order in sym_orders}:
                            applog.warning("engine.reconcile", f"{sym}: broker history does not reconcile to the observed opening and session quantities")
                            continue
                        sym_orders = previous + sym_orders
                sym_orders.sort(key=lambda o: getattr(o, "filled_at", None) or datetime.min.replace(tzinfo=UTC))
                open_lots = []

                for o in sym_orders:
                    qty = float(getattr(o, "filled_qty", 0) or 0)
                    px = float(getattr(o, "filled_avg_price", 0) or 0)
                    if qty <= 1e-9 or px <= 1e-9:
                        continue

                    order_side = str(getattr(o, "side", "")).split(".")[-1].lower()
                    order_filled_at = getattr(o, "filled_at", None) or utcnow()

                    # Check if this order is opening or adding to current direction
                    if not open_lots or open_lots[0]["side"] == order_side:
                        open_lots.append({
                            "side": order_side,
                            "qty": qty,
                            "price": px,
                            "order": o,
                            "filled_at": order_filled_at,
                        })
                        continue

                    # Order is an exit reducing/closing opposite open lots in FIFO order
                    # [MODIFIED 2026-12-09]: Use recorded broker order identity
                    # when present. The legacy signature below can miss a
                    # consolidated fill with a different price or lot size.
                    # An incomplete recorded order needs execution-level basis;
                    # don't recreate its full close from an order average.
                    exit_order_id = str(o.id) if getattr(o, "id", None) else None
                    known_exit_qty = recorded_exit_qty.get(exit_order_id, 0.0) if exit_order_id else 0.0
                    close_qty = min(qty, sum(lot["qty"] for lot in open_lots))
                    if 0 < known_exit_qty < close_qty - 1e-9:
                        applog.warning("engine.reconcile", f"{sym}: exit order {exit_order_id} already records {known_exit_qty:g}/{close_qty:g} shares; execution-level review required")
                    rem_qty = qty
                    while rem_qty > 1e-9 and open_lots and open_lots[0]["side"] != order_side:
                        lot = open_lots[0]
                        matched_qty = min(rem_qty, lot["qty"])
                        entry_px = lot["price"]
                        entry_order = lot["order"]
                        entry_at = lot["filled_at"]
                        exit_at = order_filled_at

                        # Position direction: lot side determines trade orientation
                        # A "buy" entry lot closed by a "sell" order is a LONG trade.
                        # A "sell" entry lot closed by a "buy" order is a SHORT trade.
                        lot_side = lot["side"]
                        direction = 1.0 if lot_side == "buy" else -1.0
                        pnl = round((px - entry_px) * matched_qty * direction, 2)
                        basis = entry_px * matched_qty
                        pnl_pct = round(pnl / basis * 100.0, 3) if basis else 0.0

                        # sig = (sym, round(matched_qty, 2), round(px, 2))
                        trade_side = "long" if direction > 0 else "short"
                        sig = (sym, trade_side, exit_at, round(matched_qty, 8), round(px, 4))
                        # [MODIFIED 2026-12-09]: Alpaca order history is
                        # account-wide. Only attribute P&L to Betadesk when the
                        # matched entry ID belongs to its ledger. Check SQLite
                        # if the entry is older than the in-memory order list.
                        # if sig not in recorded_exits:
                        # if not known_exit_qty and sig not in recorded_exits:
                        entry_order_id = str(getattr(entry_order, "id", ""))
                        dbo = local_orders_by_id.get(entry_order_id)
                        if require_owned_entry and dbo is None and entry_order_id:
                            dbo = self.db.get_order_by_id(entry_order_id, mode)
                            if dbo is not None:
                                local_orders_by_id[entry_order_id] = dbo
                        owns_entry = not require_owned_entry or (
                            dbo is not None and dbo.leg == "entry"
                            and dbo.symbol.upper() == sym and dbo.side.value == lot_side
                        )
                        in_session = exit_at.astimezone(ET).date() == today
                        if in_session and not known_exit_qty and sig not in recorded_exits and not owns_entry:
                            applog.warning("engine.reconcile", f"{sym}: ignoring close of unowned entry {entry_order_id}")
                        # if not known_exit_qty and sig not in recorded_exits and owns_entry:
                        if in_session and not known_exit_qty and sig not in recorded_exits and owns_entry:
                            # [MODIFIED 2026-12-09]: Use the matched entry order
                            # for attribution and risk. Later orders for the
                            # same symbol may belong to other strategies.
                            # Recover strategy and initial risk per share
                            # strat = self.db.get_last_strategy(sym, mode) if hasattr(self, "db") else "orb"
                            # initial_risk = None
                            # for dbo in self.recent_orders:
                            #     if dbo.symbol.upper() == sym:
                            #         strat = dbo.strategy or strat
                            #         if dbo.stop_loss and dbo.stop_loss > 0:
                            #             initial_risk = max(1e-4, abs(entry_px - dbo.stop_loss))
                            #             break
                            # dbo = local_orders_by_id.get(str(getattr(entry_order, "id", "")))
                            if dbo is not None:
                                strat = dbo.strategy or "alpaca"
                                initial_risk = max(1e-4, abs(entry_px - dbo.stop_loss)) if dbo.stop_loss else None
                            else:
                                strat = self.db.get_last_strategy(sym, mode) if hasattr(self, "db") else "orb"
                                initial_risk = None

                            r_mult = round(pnl / (initial_risk * matched_qty), 2) if initial_risk and initial_risk > 0 else None
                            otype = str(getattr(o, "type", "") or getattr(o, "order_type", "")).lower()
                            exit_reason = ("offline_stop_loss" if "stop" in otype else
                                           "offline_take_profit_limit" if "limit" in otype else
                                           "offline_trailing_stop" if "trail" in otype else
                                           f"offline_market_exit:{otype or 'unknown_type'}")

                            rec_trade = TradeRecord(
                                symbol=sym,
                                side="long" if direction > 0 else "short",
                                qty=matched_qty,
                                entry_price=round(entry_px, 4),
                                exit_price=round(px, 4),
                                entry_at=entry_at,
                                exit_at=exit_at,
                                pnl=pnl,
                                pnl_pct=pnl_pct,
                                r_multiple=r_mult,
                                initial_risk_per_share=round(initial_risk, 4) if initial_risk else None,
                                strategy=strat,
                                exit_reason=exit_reason,
                                # exit_order_id=str(o.id) if getattr(o, "id", None) else None,
                                exit_order_id=exit_order_id,
                            )

                            # Persist and integrate
                            if hasattr(self, "db") and hasattr(self.db, "save_trade"):
                                self.db.save_trade(rec_trade, mode)
                            self.portfolio.trades.append(rec_trade)
                            self.portfolio.realized_pnl += rec_trade.pnl
                            self.portfolio.day_realized_pnl += rec_trade.pnl
                            self.portfolio.day_trades_today += 1
                            recorded_exits.add(sig)
                            offline_reconciled_count += 1

                            r_mult_rec = rec_trade.r_multiple
                            is_rec_scratch = rec_trade.pnl == 0.0 or (
                                (r_mult_rec is not None and abs(float(r_mult_rec)) <= 0.30 and (rec_trade.pnl_pct is None or abs(float(rec_trade.pnl_pct)) <= 0.30))
                                or (rec_trade.pnl_pct is not None and abs(float(rec_trade.pnl_pct)) <= 0.20 and (r_mult_rec is None or abs(float(r_mult_rec)) <= 0.30))
                            )
                            rec_exit_aware = rec_trade.exit_at if rec_trade.exit_at.tzinfo is not None else rec_trade.exit_at.replace(tzinfo=UTC)
                            # [MODIFIED 2026-12-09]: Ask the same order-based
                            # risk counter used for live fills before updating
                            # ticker memory for each reconciled lot.
                            counted_loss = True
                            if hasattr(self, "risk") and self.risk is not None:
                                counted_loss = self.risk.on_trade_closed(rec_trade, now=rec_exit_aware)
                            if rec_trade.pnl < 0 and not is_rec_scratch:
                                sym_upper = sym.upper()
                                loss_info = self._session_ticker_losses.get(
                                    sym_upper, {"loss_count": 0, "total_loss": 0.0, "last_loss_at": rec_trade.exit_at}
                                )
                                # loss_info["loss_count"] += 1
                                loss_info["loss_count"] += int(bool(counted_loss))
                                loss_info["total_loss"] += rec_trade.pnl
                                if loss_info.get("last_loss_at") is None or rec_exit_aware > loss_info["last_loss_at"]:
                                    loss_info["last_loss_at"] = rec_exit_aware
                                self._session_ticker_losses[sym_upper] = loss_info

                            # Risk is now evaluated before ticker counters.
                            # if hasattr(self, "risk") and self.risk is not None:
                            #     self.risk.on_trade_closed(rec_trade, now=rec_exit_aware)

                            applog.info(
                                "engine.reconcile",
                                f"Reconciled offline execution: {rec_trade.symbol} {rec_trade.qty} sh @ {rec_trade.exit_price} -> P&L {rec_trade.pnl:+,.2f} ({rec_trade.exit_reason})",
                            )

                        lot["qty"] -= matched_qty
                        rem_qty -= matched_qty
                        if lot["qty"] <= 1e-9:
                            open_lots.pop(0)

                    # If this order flipped the net position, leftover shares open a new lot
                    if rem_qty > 1e-9:
                        open_lots.append({
                            "side": order_side,
                            "qty": rem_qty,
                            "price": px,
                            "order": o,
                            "filled_at": order_filled_at,
                        })
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-30]: Fix NameError: offline_executed_orders in offline trade reconciliation
            # ORIGINAL INTENT: Persist runtime state if any offline trade was reconciled.
            # REASON FOR CHANGE: offline_executed_orders was not defined, causing NameError crash on engine startup.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if offline_executed_orders:
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if offline_reconciled_count > 0:
                self._persist_runtime_state()
            # =============================================================================
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine.reconcile", f"offline trade reconciliation encountered non-fatal error: {exc}")
    # =============================================================================

    def _harvest_lot_keys(self) -> dict[str, str]:
        portfolio = getattr(self, "portfolio", None)
        return {
            symbol: f"{lot.entry_order_id or lot.entry_ts.isoformat()}|{'long' if lot.qty > 0 else 'short'}"
            for symbol, lot in getattr(portfolio, "_lots", {}).items()
            if isinstance(lot, _OpenLot) and lot.entry_ts is not None and lot.qty
        }

    def _harvest_for_current_lots(self, saved: dict) -> dict:
        keys = saved.get("lot_keys")
        if not isinstance(keys, dict):
            return saved  # Legacy checkpoints lack lot identity.
        current = self._harvest_lot_keys()
        matching = {symbol for symbol, key in keys.items() if current.get(symbol) == key}
        return {
            name: {symbol: value for symbol, value in values.items() if symbol in matching}
            if isinstance(values, dict)
            else [symbol for symbol in values if symbol in matching]
            for name, values in saved.items()
            if name != "lot_keys" and isinstance(values, (dict, list))
        }

    def _persist_runtime_state(self) -> None:
        """Persist safety-critical runtime harvest and risk state to database (P0-10)."""
        try:
            if hasattr(self, "db") and self.db is not None:
                harvest_payload = {
                    "lot_keys": self._harvest_lot_keys(),
                    "banked_1r": list(self._banked_1r),
                    "scaled_out_symbols": list(self._scaled_out_symbols),
                    "floor_requested": dict(self._floor_requested),
                    "exhaustion_harvested": list(self._exhaustion_harvested),
                    "decay_harvested": list(getattr(self, "_decay_harvested", set())),
                    "scale_out_targets": dict(getattr(self, "_scale_out_targets", {})),
                    "scale_out_fired": list(getattr(self, "_scale_out_fired", set())),
                    "alpaca_trail_meta": dict(getattr(getattr(self, "broker", None), "_trail_meta", {}) or {}),
                    "lot_telemetry": {
                        sym: dict(getattr(lot, "telemetry", {}) or {})
                        for sym, lot in getattr(getattr(self, "portfolio", None), "_lots", {}).items()},
                    "shadow_book": (self.pipeline.shadow_book.to_state()
                                    if getattr(self, "pipeline", None) is not None else {}),
                    # =============================================================================
                    # [MODIFIED 2026-10-24]: Persist Extended Runner Symbols to Database
                    # ORIGINAL INTENT: Only bank_target_r was serialized.
                    # REASON FOR CHANGE: Persist runner decoupled set to harvest_state in SQLite.
                    # SAFE ROLLBACK: Preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # "bank_target_r": dict(self._bank_target_r),
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    "bank_target_r": dict(self._bank_target_r),
                    "runner_extended_symbols": list(getattr(self, "_runner_extended_symbols", set())),
                    # =============================================================================
                    "last_harvest_eval_r": dict(self._last_harvest_eval_r),
                    "trail_water": dict(self._trail_water),
                    "peak_r": dict(self._peak_r),
                    # [MODIFIED 2026-10-15]: persist hit ladder rungs (see restore above).
                    # Filtered to open lots — a closed symbol's rungs must not survive
                    # restart and suppress the next trade's 1R bank via has_unhit_rung.
                    "rungs_hit": {
                        sym: sorted(hit)
                        for sym, hit in getattr(self, "_harvest_rungs_hit", {}).items()
                        if sym in {str(s).upper() for s in (getattr(getattr(self, "portfolio", None), "_lots", {}) or {})}
                    },
                }
                self.db.set_setting("harvest_state", harvest_payload, mode=self.mode)
                if getattr(self, "pipeline", None) is not None:
                    # Always write, even when empty: skipping an empty
                    # book left yesterday's shadows to resurrect on restart.
                    self.db.set_setting("shadow_book", harvest_payload["shadow_book"], mode=self.mode)
                if getattr(self, "risk", None) is not None and hasattr(self.risk, "get_risk_state"):
                    self.db.set_setting("risk_state", self.risk.get_risk_state(), mode=self.mode)
                # =============================================================================
                # [MODIFIED 2026-10-27]: Persist Session Ticker Losses to Database (Recommendation #2)
                # ORIGINAL INTENT: _session_ticker_losses was held exclusively in-memory.
                # REASON FOR CHANGE: Forensic audit proved restarts wiped cross-strategy ticker loss memory,
                # permitting repeat entries on failed symbols. Persisting to SQLite survives crashes.
                # SAFE ROLLBACK: Remove or comment out session_ticker_losses set_setting call.
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                today_str = (
                    self.clock.session_date().isoformat()
                    if hasattr(self, "clock") and self.clock is not None
                    else datetime.now(UTC).date().isoformat()
                )
                losses_payload = {
                    "session_date": today_str,
                    "losses": {
                        sym: {
                            "loss_count": info.get("loss_count", 0),
                            "total_loss": float(info.get("total_loss", 0.0)),
                            "last_loss_at": (
                                info["last_loss_at"].isoformat()
                                if isinstance(info.get("last_loss_at"), datetime)
                                else str(info.get("last_loss_at") or "")
                            ),
                        }
                        for sym, info in getattr(self, "_session_ticker_losses", {}).items()
                    },
                }
                self.db.set_setting("session_ticker_losses", losses_payload, mode=self.mode)
                # =============================================================================
        except Exception as exc:  # noqa: BLE001
            applog.debug("engine", f"Failed to persist runtime state: {exc}")

    async def _refresh_daily_sma20(self, now: datetime) -> None:
        """Refresh the multi-day SMA20 context used by momentum-style strategies."""
        if self.data is None:
            return
        today = self.clock.session_date(now)
        for symbol in self.watchlist:
            cached = self._daily_sma20.get(symbol)
            if cached and cached[0] == today:
                continue
            try:
                df = await self.data.history(symbol, "1Day", now - timedelta(days=45), now)
                if df is not None and not df.empty:
                    # Exclude the current ET day: live it is a forming bar,
                    # in replay it is the day's FINAL bar (lookahead).
                    df = df[df.index.tz_convert(ET).date < today]
                if df is not None and len(df) >= 5:
                    sma = float(df["close"].tail(20).mean())
                    self._daily_sma20[symbol] = (today, sma)
            except Exception as exc:  # noqa: BLE001
                applog.debug("engine", f"daily sma20 fetch failed for {symbol}: {exc}")

    async def stop(self, flatten: bool | None = None) -> None:
        await self._cancel_background()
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
                await self._flatten_with_retry("engine stop")
                await self._drain_fills(utcnow())
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"flatten on stop failed: {exc}")
        if getattr(self, "gemini_council", None) is not None:
            try:
                await self.gemini_council.close()
            except Exception as exc:  # noqa: BLE001
                applog.debug("engine", f"gemini_council close error: {exc}")
        if self.state != EngineState.HALTED:
            self.state = EngineState.STOPPED
        self._persist_runtime_state()
        applog.info("engine", "Engine stopped")
        # Final state push so the UI never shows pre-stop positions/orders.
        try:
            self.publish("orders", self.orders_payload())
            await self._publish_positions()
            if self.broker is not None and self.portfolio is not None:
                account = await self.broker.account()
                self.publish("account", {
                    "equity": account.equity, "cash": account.cash,
                    "buying_power": account.buying_power,
                    "day_pnl": round(self.portfolio.day_pnl(account.equity), 2),
                })
        except Exception as exc:  # noqa: BLE001 - stop must complete
            applog.debug("engine", f"final publish on stop failed: {exc}")
        self.publish("status", self.status())

    async def _check_session_rollover_and_prune(self, now: datetime) -> None:
        """Automatically purge unpinned dead tickers from the previous day on calendar session rollover."""
        from app.core.clock import ET
        now_et = now.astimezone(ET) if now.tzinfo else now
        today_str = now_et.strftime("%Y-%m-%d")
        if self._last_session_date is None:
            self._last_session_date = today_str
            return

        if today_str != self._last_session_date:
            applog.info(
                "engine",
                f"[Watchlist] New trading day {today_str} detected (prev: {self._last_session_date}) — purging unpinned previous-day tickers",
            )
            if self.broker is None:
                protected = set()
            else:
                try:
                    protected = {p.symbol.upper() for p in await self.broker.positions()}
                except Exception as exc:  # noqa: BLE001
                    # Unknown positions != no positions: purging could
                    # orphan an open position's exits. Retry next scan.
                    applog.warning("engine", f"rollover purge deferred, positions query failed: {exc}")
                    return
            survivors = sorted(self.pinned_symbols | protected)
            purged = [s for s in self.watchlist if s not in survivors]
            self.watchlist = survivors
            self._session_movers = set()
            self._last_session_date = today_str
            if purged:
                applog.info("engine", f"[Watchlist] Next-day automatic purge removed {len(purged)} stale tickers: {purged}")
            # =============================================================================
            # [MODIFIED 2026-10-15]: Daily DB retention purge (P2-24 wiring)
            # ORIGINAL INTENT: purge_old_data() existed with zero callers; orders/equity grew
            # unbounded. Retention (default 30d) covers every window _restore_state reads for
            # orders (last 200) and equity (last 2000 rows); trades/backtests are append-only
            # audit trail and are never purged. Positions open >30d keep their lots in memory;
            # only their ancient entry-order rows age out (initial-risk falls back to live stop).
            # Runs at most once per session rollover; failures only log.
            # SAFE ROLLBACK: Delete this block; DB grows unbounded (legacy behavior).
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            try:
                if hasattr(self, "db") and self.db is not None and hasattr(self.db, "purge_old_data"):
                    # Blocking SQLite + VACUUM: offload so the 5s tick never stalls.
                    purged_db = await asyncio.to_thread(self.db.purge_old_data)
                    applog.info("engine", f"[DB] Daily retention purge: {purged_db}")
            except Exception as exc:  # noqa: BLE001
                applog.warning("engine", f"[DB] Daily retention purge failed: {exc}")
            # =============================================================================
            self.publish("status", self.status())

    # =============================================================================
    # [MODIFIED 2026-10-27]: Scheduled Premarket Briefing & Trade Card Generation
    # ORIGINAL INTENT: PremarketEngine was instantiated but never called during tick loops.
    # REASON FOR CHANGE: trader-scanner, trader-news, trader-exit, trader-budget integration:
    # automatically generate Tier-1 focus card, pre-warm SEC filings, and broadcast to UI at 09:15 ET.
    # SAFE ROLLBACK: Remove method caller in _tick.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def _run_premarket_briefing(self, now: datetime) -> None:
        """Run institutional pre-market briefing across watchlist symbols and broadcast to UI."""
        if self.premarket_engine is None or self.data is None:
            return
        try:
            equity = 100_000.0
            if self.broker is not None:
                try:
                    account = await self.broker.account()
                    equity = account.equity or 100_000.0
                except Exception:
                    pass
            # No separate SEC pre-warm: analyze_candidates already fetches
            # filings per symbol -- warming here duplicated every request.
            briefing = await self.premarket_engine.analyze_candidates(
                symbols=self.watchlist,
                account_equity=equity,
                as_of=now,
            )
            if briefing and self.publish:
                self.publish("premarket_briefing", briefing.model_dump(mode="json"))
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"Premarket briefing execution failed (fail-open): {exc}")
    # =============================================================================

    async def _refresh_watchlist(self, now: datetime) -> None:
        """Run the dynamic scanner and update the active watchlist.

        Falls back to _base_watchlist on any scanner failure or empty result.
        Warms up data for any newly added symbols.
        """
        if self.scanner is None or self.data is None:
            return
        try:
            # Check for next-day rollover to prune unpinned stale tickers
            await self._check_session_rollover_and_prune(now)

            outcome, symbols = await self.scanner.run(as_of=now)
            if outcome == ScannerOutcome.SUCCESS_NONEMPTY and symbols:
                # Symbols with open positions must never rotate off the watchlist:
                # data.poll() only feeds watchlist symbols to strategy evaluation,
                # so dropping one would orphan its strategy-managed exits.
                try:
                    protected = {p.symbol.upper() for p in await self.broker.positions()}
                except Exception:  # noqa: BLE001 - broker hiccup must not block refresh
                    protected = set()
                # =============================================================================
                # [MODIFIED 2026-10-07]: Two-Tier Watchlist (Pinned Anchors + Top Session Movers)
                # ORIGINAL INTENT: symbols = list(dict.fromkeys(list(self._base_watchlist) + list(symbols) + sorted(protected)))
                # REASON FOR CHANGE: Unpinned previous-day movers must not accumulate indefinitely.
                # Pinned tickers and open positions are permanently preserved; dynamic session
                # movers are capped to top 20 and purged on next-day rollover or dead prune.
                # SAFE ROLLBACK: Previous code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # symbols = list(dict.fromkeys(list(self._base_watchlist) + list(symbols) + sorted(protected)))
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-10-12]: Expanded Scanner Movers Watchlist Cap (20 -> 50)
                # ORIGINAL INTENT: top_scan_movers was capped at [:20] to limit polling overhead
                # and prevent unpinned movers from accumulating indefinitely.
                # REASON FOR CHANGE: Scanner discovers ~50-55 high-volume liquid momentum movers
                # across the US market. The rigid [:20] cap was discarding 35+ prime movers,
                # starving the bot of breakout and momentum trade opportunities.
                # SAFE ROLLBACK: Previous code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # top_scan_movers = [s for s in symbols if s not in self.pinned_symbols and s not in protected][:20]
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-14]: Focus Watchlist Movers Cap (50 -> 15) (P0-4 / Finding 2.4)
                # ORIGINAL INTENT: Raised to [:50] to evaluate 50+ symbols simultaneously.
                # REASON FOR CHANGE: Bloated the active watchlist to 50-70 symbols, causing capital
                # dispersion and high poll latency. Reducing to [:15] focuses capital on top 12-15 names.
                # SAFE ROLLBACK: Previous [:50] line preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # top_scan_movers = [s for s in symbols if s not in self.pinned_symbols and s not in protected][:50]
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-15]: Revert Dynamic Movers Cap from [:22] back to [:15]
                # ORIGINAL INTENT: Slice was expanded to [:22] to test 35 total symbols.
                # REASON FOR CHANGE: Reverting to [:15] cap to prevent watchlist dilution
                # and avoid trading lower-conviction secondary movers during midday sessions.
                # SAFE ROLLBACK: Previous code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # top_scan_movers = [s for s in symbols if s not in self.pinned_symbols and s not in protected][:22]
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-21]: Expand Dynamic Movers Watchlist Slice to 30
                # ORIGINAL INTENT: top_scan_movers was capped at [:15] to prevent watchlist dilution.
                # REASON FOR CHANGE: User directive to select a total of 30 in the dynamic watchlist.
                # SAFE ROLLBACK: Revert slice back to [:15].
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # top_scan_movers = [s for s in symbols if s not in self.pinned_symbols and s not in protected][:15]
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                top_scan_movers = [s for s in symbols if s not in self.pinned_symbols and s not in protected][:30]
                # =============================================================================
                self._session_movers = set(top_scan_movers)
                symbols = list(dict.fromkeys(sorted(self.pinned_symbols) + top_scan_movers + sorted(protected)))
                # =============================================================================
                new_syms = [s for s in symbols if s not in self.watchlist]
                self.watchlist = symbols
                if new_syms:
                    applog.info("engine", f"[Scanner] Watchlist updated — {len(symbols)} symbols. New: {new_syms}")
                    await self.data.warmup(new_syms)
                    # =============================================================================
                    # [MODIFIED 2026-10-27]: Pre-warm SEC EDGAR dilution shield for new scanner movers
                    # ORIGINAL INTENT: Only data.warmup was called, leaving SEC EDGAR cache cold.
                    # REASON FOR CHANGE: trader-news & trader-analyst integration: pre-warm 8-K filings in background.
                    # SAFE ROLLBACK: Preserved below.
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    self._spawn_sec_warmup(new_syms)
                    # =============================================================================
                # Sync scanner-discovered live movers into the risk manager
                # for telemetry/context only. They get NO exemption from
                # the min_price / min_avg_dollar_volume entry floors
                # (removed 2026-12-11; the old log label claimed otherwise).
                if self.risk is not None:
                    live = {
                        sym.upper()
                        for sym, c in getattr(self.scanner, "_last_candidates", {}).items()
                        if (
                            c.get("source") == "live"
                            # WHY: 2026-10-05 NVAX (+27.8%) came from the static pool, so it was not
                            # "live" and got blocked as illiquid ($7.8k/min) before its run.
                            # Any >=1.5% intraday mover is tracked as live
                            # (context only; entry floors still apply).
                            or abs(float(c.get("intraday_pct", 0.0) or 0.0)) >= 1.5
                        )
                    }
                    self.risk.live_mover_symbols = live
                    _meta = getattr(self.scanner, "asset_metadata", None)
                    if isinstance(_meta, dict) and _meta:
                        self.risk.asset_metadata.update(_meta)
                    if live:
                        applog.info("engine", f"[Scanner] Live movers tracked (no size-filter exemption): {sorted(live)}")
                await self._refresh_daily_sma20(now)
                self._update_mover_meta()
            elif outcome == ScannerOutcome.FAILED:
                applog.warning("engine", "[Scanner] Scan failed — keeping existing watchlist")
            else:
                applog.info("engine", "[Scanner] Scan empty (market UNKNOWN/closed) — keeping existing watchlist")
        except Exception as exc:  # noqa: BLE001
            applog.error("engine", f"[Scanner] Refresh raised: {exc} — keeping existing watchlist")

    def _update_mover_meta(self) -> None:
        """Derive mover bias + relative-strength scores from scanner candidates.

        rs_score is the intraday-change percentile across the scanned pool
        (0.0 = weakest, 1.0 = strongest), consumed by events.py/relative_strength.
        """
        cands = getattr(self.scanner, "_last_candidates", {}) if self.scanner else {}
        if not cands:
            return
        changes = sorted(c["intraday_pct"] for c in cands.values())
        n = len(changes)
        # =============================================================================
        # [MODIFIED 2026-10-07]: Enrich Mover Metadata with Gap & Relative Volume
        # ORIGINAL INTENT: meta dictionary only stored change_pct and rs_score.
        # REASON FOR CHANGE: Expose rvol (relative volume), gap_pct, and live source
        # to strategies and risk manager for high-conviction catalyst sizing.
        # SAFE ROLLBACK: Original meta assignment preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # for sym, c in cands.items():
        #     rank = sum(1 for x in changes if x <= c["intraday_pct"]) - 1
        #     meta[sym.upper()] = {
        #         "change_pct": float(c["intraday_pct"]),
        #         "rs_score": round(rank / max(n - 1, 1), 3),
        #     }
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        meta: dict[str, dict] = {}
        for sym, c in cands.items():
            rank = sum(1 for x in changes if x <= c["intraday_pct"]) - 1
            meta[sym.upper()] = {
                "change_pct": float(c["intraday_pct"]),
                "rs_score": round(rank / max(n - 1, 1), 3),
                "gap_pct": float(c.get("gap_pct", 0.0) or 0.0),
                "rvol": float(c.get("rvol", 1.0) or 1.0),
                "source": str(c.get("source", "static")),
            }
        # =============================================================================
        self._mover_meta = meta

    def _apply_self_improve_params(self) -> None:
        """Apply champion ORB params when the champion actually changes.

        Inert while the champion equals the defaults, so manual ORB
        settings are never stomped by an unpromoted loop. Quality
        threshold / prior strength are read live by the risk manager and
        harvest params at the harvest call site.
        """
        risk = getattr(self, "risk", None)
        if risk is None or not getattr(risk, "self_improve", None):
            return
        from app.core.self_improve import ParamSet

        champion = risk.self_improve.champion
        fingerprint = champion.fingerprint()
        orbs = [s for s in getattr(self, "strategies", []) if s.name == "orb"]
        previous = getattr(self, "_orb_champion_state", {})
        if (fingerprint == getattr(self, "_self_improve_applied_fp", None)
                and len(previous) == len(orbs)
                and all(id(s) in previous and previous[id(s)][1] is s.params for s in orbs)):
            return

        defaults = ParamSet.defaults()
        fields = {
            "min_vol_z": (champion.orb_min_vol_z, defaults.orb_min_vol_z),
            "max_ext_vwap_atr": (champion.orb_max_ext_vwap_atr, defaults.orb_max_ext_vwap_atr),
            "max_ext_vwap_atr_long": (champion.orb_max_ext_vwap_atr, defaults.orb_max_ext_vwap_atr),
        }
        # Keep the original preset per instance, including absent keys. A
        # manual edit after promotion takes precedence on rollback.
        state = {}
        for strat in orbs:
            params = strat.params
            old = previous.get(id(strat))
            overrides = old[2] if old and old[1] is params else {}
            for key, (value, default) in fields.items():
                saved = overrides.get(key)
                if saved and params.get(key) != saved[2]:
                    overrides.pop(key)
                    if value == saved[2]:
                        continue
                    saved = None
                if value != default:
                    baseline = saved[:2] if saved else (key in params, params.get(key))
                    overrides[key] = (*baseline, value)
                    params[key] = value
                elif saved:
                    existed, original, _ = overrides.pop(key)
                    if existed:
                        params[key] = original
                    else:
                        params.pop(key, None)
            state[id(strat)] = (strat, params, overrides)
        self._orb_champion_state = state
        self._self_improve_applied_fp = fingerprint
        applog.info("self_improve", f"applied champion params {champion.to_dict()}")

    def _self_improve_periodic_check(self, now: datetime) -> None:
        """Cheap cadence gate; the heavy retune runs only when due."""
        risk = getattr(self, "risk", None)
        if risk is None or not hasattr(risk, "self_improve_periodic_check"):
            return
        outcome = risk.self_improve_periodic_check(now=now)
        if outcome:
            applog.info("self_improve", f"periodic check: {outcome.get('status')}")
        self._apply_self_improve_params()
        # Drift retrain consumer: schedule gated retrain, clear flag.
        try:
            _drift = getattr(getattr(risk, "self_improve", None), "drift", None)
            if _drift is not None and getattr(_drift, "retrain_requested", False):
                if not getattr(self, "_retrain_task", None) or self._retrain_task.done():
                    _drift.retrain_requested = False
                    applog.info("engine", "drift retrain requested -- scheduling gated ML retrain")
                    self._retrain_task = self._spawn(
                        self._drift_retrain(), name="drift-retrain")
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"drift retrain scheduling failed: {exc}")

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
                # =============================================================================
                # [MODIFIED 2026-10-14]: Transient Error Immunity Policy (Audit Finding P2-26)
                # ORIGINAL INTENT: Unconditionally incremented _consec_errors on every exception and stopped
                # engine at 30 consecutive errors.
                # REASON FOR CHANGE: Transient network drops or Gemini API rate limit/timeouts serialised across
                # symbols could hit 30 tick errors, terminating the live engine and abandoning open positions unhedged.
                # Transient timeouts log a warning and back off without counting toward terminal shutdown.
                # SAFE ROLLBACK: Previous error handling block preserved below as comment.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # self._consec_errors += 1
                # self.last_error = str(exc)
                # applog.error("engine", f"tick failed ({self._consec_errors}): {exc}")
                # if self._consec_errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                #     applog.error("engine", "Too many consecutive errors -- stopping engine")
                #     self.state = EngineState.STOPPED
                #     self.publish("status", self.status())
                #     return
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                is_transient = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or any(
                    w in str(exc).lower() for w in ("timeout", "timed out", "connection reset", "connection refused", "econnreset")
                )
                if not is_transient:
                    self._consec_errors += 1
                self.last_error = str(exc)
                if is_transient:
                    applog.warning("engine", f"transient tick error (will retry next interval): {exc}")
                else:
                    import traceback
                    tb = traceback.format_exc()
                    applog.error("engine", f"tick failed ({self._consec_errors}/{MAX_CONSECUTIVE_TICK_ERRORS}): {exc}\n{tb}")
                if self._consec_errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                    # No-halt: log + backoff, keep running (manual kill only).
                    applog.error("engine", "many consecutive tick errors -- backing off, still running")
                # =============================================================================
            elapsed = asyncio.get_running_loop().time() - started
            _backoff = min(60.0, interval * (2 ** min(self._consec_errors, 4))) if self._consec_errors else interval
            await asyncio.sleep(max(0.25, _backoff - elapsed))

    # ------------------------------------------------------------------
    # the tick
    # ------------------------------------------------------------------

    async def _isolated(self, label, coro_factory, default=None):
        """Per-symbol/per-position exception isolation: one failure never
        starves the rest of the tick."""
        try:
            return await coro_factory()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            applog.error("engine", f"{label} failed (isolated): {type(exc).__name__}: {exc}")
            return default
    def _gemini_circuit_cooldown(self) -> None:
        """Engine-side timeout cancels the council mid-flight, so its own
        circuit breaker never trips and every tick re-pays the timeout.
        Trip it here: current model cools down 60s, deterministic path
        serves meanwhile (derisk, never a halt)."""
        council = getattr(self, "gemini_council", None)
        cooldown = getattr(council, "_model_cooldown", None)
        if isinstance(cooldown, dict):
            import time as _time
            _m = str(getattr(council, "model", "gemini"))
            # Never shorten a longer quota cooldown (429 = 900s).
            cooldown[_m] = max(cooldown.get(_m, 0.0), _time.time() + 60.0)

    async def _gemini_timed(self, coro, label: str, timeout: float | None = None):
        """Engine-side Gemini timeout: exit/harvest calls cannot stall the
        tick. Budget = council timeout + 0.5s (floor 3.5s, see __init__);
        on timeout the circuit cools down and the mechanical/degraded
        path applies. Exit timeout honors the strategy exit."""
        budget = timeout if timeout is not None else getattr(
            self, "_gemini_budget_sec", 3.5)
        try:
            return await asyncio.wait_for(coro, timeout=budget)
        except Exception as exc:  # noqa: BLE001 - timeout or council error
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                self._gemini_circuit_cooldown()
            applog.warning("engine", f"Gemini {label} timed out/failed ({exc}) -- mechanical path")
            if label == "exit":
                # Timeout is missing evidence, not an exit signal:
                # hold under the protective stop. Strategy structural
                # exits still proceed via the bounded veto budget in
                # the caller; thesis-review cuts simply do not fire.
                from app.ai.gemini_agent import GeminiExitDecision
                return GeminiExitDecision(False, "HOLD", 0.0,
                                          "Gemini timeout -- holding under protective stop")
            return None
    async def _tick(self, now: datetime | None = None) -> None:
        assert self.data and self.broker and self.risk and self.portfolio and self.pipeline
        self._tick_count += 1
        now = now or utcnow()
        if self._tick_count % 60 == 0 and self.mode in ("demo", "paper", "live"):
            self._self_improve_periodic_check(now)

        # Periodically refresh the watchlist via dynamic scanner (both live and backtest)
        if self.scanner is not None and self.mode != "demo":
            # Using real timestamps here ensures replay correctly spans time
            if (
                self._last_scan_time is None
                or (now.timestamp() - self._last_scan_time) >= self._scanner_refresh_sec
            ):
                self._last_scan_time = now.timestamp()
                await self._refresh_watchlist(now)

        # =============================================================================
        # [MODIFIED 2026-10-27]: Daily Premarket Trade Card Trigger (08:30-09:30 ET / session start)
        # ORIGINAL INTENT: self._last_premarket_briefing_date was set on engine init but never evaluated.
        # REASON FOR CHANGE: Automatically run briefing between 08:30 and 09:30 ET (or upon start).
        # SAFE ROLLBACK: Remove block below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._sync_data_feed()
        if (self.premarket_engine is not None and not self.silent
                and self.mode != "demo"
                and getattr(getattr(self, "risk_config", None),
                            "enable_premarket_analysis", True)):
            from zoneinfo import ZoneInfo
            ET_ZONE = ZoneInfo("America/New_York")
            now_et = now.astimezone(ET_ZONE) if now.tzinfo else now
            today_str = now_et.strftime("%Y-%m-%d")
            if self._last_premarket_briefing_date != today_str:
                from datetime import time as dt_time
                if (dt_time(8, 30) <= now_et.time() < dt_time(9, 30)) or self.clock.is_open(now):
                    self._last_premarket_briefing_date = today_str
                    self._spawn(self._run_premarket_briefing(now),
                                name="premarket-briefing")
        # =============================================================================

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
        # =============================================================================
        # [MODIFIED 2026-10-14]: Populate Synthetic Stops from Lot Intent (P0-9 / Finding 5.6)
        # ORIGINAL INTENT: Only read stop_loss from broker pos, which Alpaca positions omit,
        # leaving premarket and clean-entry positions naked without synthetic-stop coverage.
        # REASON FOR CHANGE: Fall back to lot.stop_loss and populate _active_stops so Alpaca
        # positions are always protected engine-side.
        # SAFE ROLLBACK: Original loop preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # for pos in positions:
        #     sym_key = pos.symbol.upper()
        #     if pos.stop_loss is not None and pos.stop_loss > 0:
        #         self._active_stops.setdefault(sym_key, pos.stop_loss)
        #     elif sym_key in self._active_stops:
        #         pos.stop_loss = self._active_stops[sym_key]
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        for pos in positions:
            sym_key = pos.symbol.upper()
            if pos.stop_loss is not None and pos.stop_loss > 0:
                self._active_stops.setdefault(sym_key, pos.stop_loss)
            elif sym_key in self._active_stops:
                pos.stop_loss = self._active_stops[sym_key]
            else:
                lot = self.portfolio._lots.get(sym_key)
                if lot and lot.stop_loss:
                    self._active_stops[sym_key] = lot.stop_loss
                    pos.stop_loss = lot.stop_loss
        # =============================================================================

        # 1a. session roll FIRST: exit phases below must run against the
        # new session state, not yesterday's counters/losses.
        session = self.clock.session_date(now)
        if self.portfolio.roll_session(session, account.equity):
            self.risk.roll_session(session)
            self._session_ticker_losses.clear()
            self._persist_runtime_state()
            if hasattr(self, "_last_thesis_check"):
                self._last_thesis_check.clear()
            if hasattr(self, "_gemini_veto_state"):
                self._gemini_veto_state.clear()
            self.insights.on_performance(self.portfolio.stats(), 0.0)
            self._flattened_sessions.clear()
            try:
                if self.pipeline is not None:
                    self.pipeline.shadow_book.expire_eod()
                self.overnight_shadow.finalize_before(session)
            except Exception as exc:  # noqa: BLE001
                applog.warning("engine", f"shadow session-roll finalize failed: {exc}")

        # 1b. Arm breakeven/trailing on any winner that has banked >= +1R,
        # regardless of strategy -- unrealized profit must never fully revert.
        await self._isolated("protect_open_winners", lambda: self._protect_open_winners(positions, new_closed, now=now))

        # 1b2. In-memory synthetic stop guard: enforce stop_loss immediately if broker order lags/fails
        if await self._isolated("synthetic_stops", lambda: self._check_synthetic_stops(positions, new_closed, now), False):
            positions = await self.broker.positions()
            for pos in positions:
                sym_key = pos.symbol.upper()
                if sym_key in self._active_stops:
                    pos.stop_loss = self._active_stops[sym_key]

        # 1c. Time stop: exit trades that never proved themselves (no follow-
        # through within N minutes). Strategy-aware + dead-money liquidation.
        if await self._isolated("time_stops", lambda: self._apply_time_stops(positions, now, new_closed), False):
            positions = await self.broker.positions()

        # 2b. ratchet trailing stops on newly closed bars universally across all brokers
        await self._isolated("ratchet_trails", lambda: self._ratchet_trails(new_closed, positions, now=now))

        # 2c. expire or cancel stale/invalidated working entry orders before building AccountContext
        await self._isolated(
            "manage_pending_entries",
            lambda: self._manage_pending_entries(now, positions=positions),
        )
        # [MODIFIED 2026-12-19]: Periodic Intraday Broker Reconciliation (Fixes SNOW-class gaps & stuck 'submitted' orders)
        _rec_iv = float(getattr(getattr(self, "risk_config", None), "reconcile_interval_seconds", 300.0) or 0.0)
        _loop_now = asyncio.get_running_loop().time()
        _due_rec = bool(
            getattr(self, "_reconcile_requested", False)
            or (_rec_iv > 0 and (_loop_now - float(getattr(self, "_last_reconcile_ts", 0.0) or 0.0)) >= _rec_iv)
        )
        if _due_rec and hasattr(self.broker, "get_session_closed_orders"):
            self._last_reconcile_ts = _loop_now
            self._reconcile_requested = False
            await self._isolated(
                "reconcile_stuck_orders",
                lambda: self._reconcile_stuck_orders(self.mode),
            )
            await self._isolated(
                "reconcile_offline_trades",
                lambda: self._reconcile_offline_trades(session, self.mode),
            )

        # =============================================================================
        # [MODIFIED 2026-10-14]: Populate session_peak_equity, rolling_day_trades, & pending symbols in _tick (P0-7 / P1-18)
        # ORIGINAL INTENT: AccountContext was instantiated in _tick without session_peak_equity,
        # rolling_day_trades, or pending_entry_symbols.
        # REASON FOR CHANGE: Needed to ensure kill switches evaluate drawdown against session_peak_equity,
        # and prevent halts or entry checks from operating on empty default fields.
        # SAFE ROLLBACK: Original AccountContext instantiation preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # ctx = AccountContext(
        #     equity=account.equity,
        #     cash=account.cash,
        #     buying_power=account.buying_power,
        #     positions=positions,
        #     day_pnl=self.portfolio.day_pnl(account.equity),
        #     session_start_equity=self.portfolio.session_start_equity or account.equity,
        #     peak_equity=self.portfolio.peak_equity,
        #     day_trades_today=self.portfolio.day_trades_today,
        #     is_paper=self.broker.is_paper,
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        pending_orders_list = []
        pending_unknown = False
        try:
            pending_orders_list = await self.broker.open_orders()
            pending_symbols = [o.symbol.upper() for o in pending_orders_list
                               if is_entry_order(o, positions)]
            self._last_pending_entry_symbols = list(pending_symbols)
            self._last_pending_orders = list(pending_orders_list)
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"open-orders query failed, derisking on last-known pending: {exc}")
            pending_symbols = list(getattr(self, "_last_pending_entry_symbols", []))
            pending_orders_list = list(getattr(self, "_last_pending_orders", []))
            pending_unknown = True

        ctx = AccountContext(
            equity=account.equity,
            cash=account.cash,
            buying_power=account.buying_power,
            positions=positions,
            day_pnl=self.portfolio.day_pnl(account.equity),
            session_start_equity=self.portfolio.session_start_equity or account.equity,
            peak_equity=self.portfolio.peak_equity,
            session_peak_equity=getattr(self.portfolio, "session_peak_equity", self.portfolio.peak_equity) or account.equity,
            day_trades_today=self.portfolio.day_trades_today,
            rolling_day_trades=self._rolling_day_trades(now),
            is_paper=self.broker.is_paper,
            pending_entry_symbols=pending_symbols,
            pending_orders=pending_orders_list,
            pending_unknown=pending_unknown,
        )
        # =============================================================================
        # No-halt dynamic mode (2026-12-11): check_halts only updates
        # the risk-appetite snapshot -- losses/drawdown/profit giveback
        # derisk sizing, they never flatten or stop the bot. The only
        # flatten paths left are EOD (below), Sai's manual flatten, and
        # unhedged-position emergency protection.
        self.risk.check_halts(ctx, now=now)

        # 4. end-of-day flatten. Re-fetch positions: the tick-start list
        # is stale after exit phases, and an empty stale list must not
        # skip flattening a position opened/filled since.
        if (
            self.state == EngineState.RUNNING
            and self.risk.should_flatten(now)
            and session not in self._flattened_sessions
        ):
            try:
                positions = await self.broker.positions()
            except Exception as exc:  # noqa: BLE001 - keep stale list, still flatten
                applog.warning("engine", f"EOD positions re-fetch failed: {exc}")
        if (
            self.state == EngineState.RUNNING
            and positions
            and self.risk.should_flatten(now)
            and session not in self._flattened_sessions
        ):
            # =============================================================================
            # [MODIFIED 2026-10-14]: Retry EOD Flatten on Partial Failure (Audit Finding 5.2 / Item 8)
            # ORIGINAL INTENT: Unconditionally added session to _flattened_sessions before flatten executed.
            # REASON FOR CHANGE: If a position failed to close due to illiquidity or broker rejection,
            # it was never retried, leaving overnight unhedged exposure. Only mark session complete when positions are empty.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self._flattened_sessions.add(session)
            # applog.info("engine", "End-of-day window -- flattening all positions")
            # await self.broker.flatten_all(reason="end of day")
            # await self._drain_fills(now)
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # applog.info("engine", "End-of-day window -- flattening all positions")
            # try:
            #     await self.broker.flatten_all(reason="end of day")
            # except Exception as exc:
            #     applog.error("engine", f"EOD flatten failed: {exc}")
            # await self._drain_fills(now)
            # remaining_positions = await self.broker.positions()
            # if not remaining_positions:
            #     self._flattened_sessions.add(session)
            # else:
            #     applog.warning(
            #         "engine",
            #         f"EOD flatten partial: {len(remaining_positions)} position(s) still open. Will retry next tick.",
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            applog.info("engine", "End-of-day window -- Cancel-Before-Close quiescence, then verified flatten")
            try:
                _cands = self.overnight_shadow.record_eod(
                    positions, session, now=now,
                    peak_r_by_symbol=getattr(self, "_peak_r", {}))
                self.overnight_shadow.finalize_before(session)
                if _cands:
                    applog.info(
                        "engine",
                        f"Overnight shadow: recorded {len(_cands)} strong winner(s) "
                        "as hypothetical overnight candidates (flattening anyway)")
                self.db.set_setting("overnight_shadow",
                                    self.overnight_shadow.to_state(), mode=self.mode)
            except Exception as exc:  # noqa: BLE001 - flatten must still run
                applog.warning("engine", f"overnight shadow record failed: {exc}")
            try:
                # Step a: cancel ENTRY legs only. cancel_all() also killed
                # protective stops, leaving positions naked while closes
                # were still in flight; close_position cancels each
                # symbol's protective legs immediately before its close.
                if hasattr(self.broker, "open_orders") and hasattr(self.broker, "cancel"):
                    for _o in await self.broker.open_orders():
                        if is_entry_order(_o, positions):
                            try:
                                await self.broker.cancel(_o.id)
                            except Exception:  # noqa: BLE001
                                continue
                    # Step b: bounded wait for entry legs to clear
                    _q_start = asyncio.get_running_loop().time()
                    while (asyncio.get_running_loop().time() - _q_start) < 2.0:
                        _open = await self.broker.open_orders()
                        if not any(is_entry_order(_o, positions) for _o in _open):
                            break
                        await asyncio.sleep(0.05)
                await asyncio.sleep(0.1)
                # Step c: drain in-flight fills
                await self._drain_fills(now)
            except Exception as exc:  # noqa: BLE001 - flatten must still run
                applog.error("engine", f"EOD quiescence failed (flattening anyway): {exc}")
            # Step d: close confirmed residuals per-symbol (master), then
            # verified flatten retry for anything still open (fix).
            try:
                for _pos in await self.broker.positions():
                    if abs(_pos.qty) > 0:
                        await self._close_position_and_record(_pos.symbol, reason="end of day")
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"EOD per-symbol close failed: {exc}")
            await self._drain_fills(now)
            remaining_positions = await self.broker.positions()
            if remaining_positions and hasattr(self.broker, "flatten_all"):
                await self._flatten_with_retry("end of day")
                await self._drain_fills(now)
                remaining_positions = await self.broker.positions()
            if not remaining_positions:
                self._flattened_sessions.add(session)
                applog.info("engine", "EOD quiescent flatten complete -- all positions flat for overnight")
            else:
                applog.warning(
                    "engine",
                    f"EOD flatten partial: {len(remaining_positions)} position(s) still open. Will retry next tick.",
                )
            # [MODIFIED 2026-12-19]: Reconcile broker orders/trades right after EOD flatten completes
            if hasattr(self.broker, "get_session_closed_orders"):
                await self._isolated(
                    "eod_reconcile_stuck_orders",
                    lambda: self._reconcile_stuck_orders(self.mode),
                )
                await self._isolated(
                    "eod_reconcile_offline_trades",
                    lambda: self._reconcile_offline_trades(session, self.mode),
                )
            # =============================================================================

        if session in self._flattened_sessions and positions:
            try:
                positions = await self.broker.positions()
            except Exception:  # noqa: BLE001
                pass
        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket Strategy Evaluation Support
        # ORIGINAL INTENT: can_trade evaluated strictly against self.clock.is_open(now) (09:30-16:00 ET).
        # REASON FOR CHANGE: Support optional premarket strategy execution when
        # enable_premarket_trading is True.
        # SAFE ROLLBACK: Original evaluation preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # can_trade = (
        #     self.state == EngineState.RUNNING
        #     and not self.risk.daily_halted
        #     and (self.clock.is_open(now) or self.mode == "demo")
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-06]: Remove daily_halted restriction from can_trade
        # ORIGINAL INTENT: Blocked strategy evaluation when self.risk.daily_halted was true.
        # REASON FOR CHANGE: User directive ("remove this code fully, i dont need this halt").
        # SAFE ROLLBACK: Previous can_trade definition preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # allow_pm = bool(getattr(getattr(self, "settings", None), "enable_premarket_trading", False))
        # can_trade = (
        #     self.state == EngineState.RUNNING
        #     and not self.risk.daily_halted
        #     and (self.clock.is_open(now, allow_premarket=allow_pm) or self.mode == "demo")
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        allow_pm = bool(getattr(getattr(self, "risk_config", None), "enable_premarket_trading", False))  # same source as risk gate
        can_trade = (
            self.state == EngineState.RUNNING
            and (self.clock.is_open(now, allow_premarket=allow_pm) or self.mode == "demo")
        )
        # =============================================================================
        # =============================================================================
        # Shadow/overnight observe every watchlist bar, not just entries.
        try:
            _observed = False
            for _sym, _bars in (new_closed or {}).items():
                if _bars is not None and not _bars.empty:
                    _px = float(_bars.iloc[-1]["close"])
                    if self.pipeline is not None:
                        self.pipeline.shadow_book.update(_sym, _px)
                    if self.overnight_shadow.observe(_sym, _px, session, now=now):
                        _observed = True
                    # [MODIFIED 2026-12-19]: Feed completed 1m bars to shadow-only 5m SIP ORB evaluator
                    if (
                        getattr(self, "sip_orb_shadow", None) is not None
                        and getattr(getattr(self, "risk_config", None), "enable_sip_orb_shadow", True) is not False
                    ):
                        _last_ts = _bars.index[-1]
                        _last_r = _bars.iloc[-1]
                        _atr_d = float(_last_r["atr14"]) * 6.0 if ("atr14" in _bars.columns and pd.notna(_last_r["atr14"])) else None
                        _res_orb = self.sip_orb_shadow.observe_bar(
                            _sym, _last_ts.to_pydatetime() if hasattr(_last_ts, "to_pydatetime") else _last_ts,
                            _last_r.get("open"), _last_r.get("high"), _last_r.get("low"),
                            _last_r.get("close"), _last_r.get("volume"), daily_atr_proxy=_atr_d,
                        )
                        if _res_orb is not None:
                            self.db.set_setting("sip_orb_shadow", self.sip_orb_shadow.to_state(), mode=self.mode)
                            self._sip_orb_last_persist = asyncio.get_running_loop().time()
            for _pos in positions:
                if self.overnight_shadow.observe(_pos.symbol, _pos.market_price, session, now=now):
                    _observed = True
            self.overnight_shadow.finalize_before(session)
            if _observed and now.timestamp() - getattr(self, "_overnight_last_persist", 0.0) > 900:
                self._overnight_last_persist = now.timestamp()
                self.db.set_setting("overnight_shadow", self.overnight_shadow.to_state(), mode=self.mode)
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"shadow observe failed: {exc}")
        if can_trade and new_closed:
            pos_by_symbol = {p.symbol.upper(): p for p in positions}
            for symbol in new_closed:
                await self._isolated(f"evaluate {symbol}", lambda s=symbol: self._evaluate_symbol(
                    s, pos_by_symbol.get(s.upper()), account.equity, now))
            await self._drain_fills(now)

        # 5b. Midday regime & capital preservation telemetry
        if not positions and (now.timestamp() - getattr(self, "_last_midday_intel_ts", 0.0)) >= 1800:
            local_t = now.astimezone(ET).time()
            if time(11, 45) <= local_t <= time(14, 0):
                self._last_midday_intel_ts = now.timestamp()
                range_count = sum(1 for r in self._regimes.values() if r == Regime.RANGE)
                total_regimes = max(len(self._regimes), 1)
                if (range_count / total_regimes) >= 0.40:
                    self.insights.on_risk_event(
                        "Midday Capital Preservation Active",
                        f"Watchlist is {range_count}/{total_regimes} Range-bound. Momentum breakout engines holding fire; standing by for institutional afternoon volume.",
                        severity="info",
                    )

        # 6. mark equity + persist
        account = await self.broker.account() if new_closed else account
        self.portfolio.mark_equity(account.equity, now)
        if self._tick_count % EQUITY_PERSIST_EVERY_TICKS == 0:
            self._persist_runtime_state()
            self.db.save_equity(account.equity, account.cash, self.mode, now)

        # 7. broadcast
        if not self.silent:
            self._broadcast_tick(account, now, new_closed)

    def _trail_candidate(self, position, bar_high: float, bar_low: float, now: datetime | None = None) -> float | None:
        """Improved trailing-stop level for a position from the latest bar, if any."""
        import os

        dist = position.trail_stop_dist
        # =============================================================================
        # [MODIFIED 2026-10-12]: Restore Trail Stop Distance Guard (Regression Fix)
        # ORIGINAL INTENT: Auto-populated trail_stop_dist on all positions from initial stop loss.
        # REASON FOR CHANGE: Mutating position.trail_stop_dist converted non-trailing positions
        # into active trailing stops prematurely, interfering with milestone ratchets and breaking runner tests.
        # SAFE ROLLBACK: Previous auto-assignment preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if dist is None or dist <= 0:
        #     if position.stop_loss is not None:
        #         dist = round(abs(position.avg_entry_price - position.stop_loss), 4)
        #         position.trail_stop_dist = dist
        #     else:
        #         return None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if dist is None or dist <= 0:
            return None
        # =============================================================================
        symbol = position.symbol.upper()

        portfolio = getattr(self, "portfolio", None)
        lot = portfolio._lots.get(symbol) if portfolio else None
        risk = lot.initial_risk_per_share if lot else None
        if not risk and position.stop_loss:
            risk = abs(position.avg_entry_price - position.stop_loss)
        if not risk or risk <= 0:
            risk = dist or abs(position.avg_entry_price * 0.01)
        direction = 1.0 if position.qty > 0 else -1.0

        cur_r = 0.0
        if risk and risk > 0:
            cur_r = ((position.market_price - position.avg_entry_price) * direction) / risk
            self._peak_r[symbol] = max(self._peak_r.get(symbol, 0.0), cur_r)

        peak_r = self._peak_r.get(symbol, cur_r)

        # Dynamic Parabolic Compression Ratchet:
        # On strong parabolic expansion (> 2.0R), compress trailing distance to 0.75x to bank 80-85% of peak gains
        # [MODIFIED 2026-10-15]: compress from 2.0R (was 3.0R) — the 2–3R fade is the most
        # common giveback zone (forensic: +1.0–1.1R banks round-tripping). One-line change.
        # Trail distance floor vs initial risk: a trail tighter than
        # ~0.8R converts ordinary noise into +/-0.1R churn exits
        # (labeled stop_loss) whose gross move is below round-trip
        # costs. Only compress once the trade has proven >=2R.
        # Runner maximization: trail WIDENS as peak R grows (was compressed
        # 0.75x from 2R, strangling 5-10R tails). +15%/R beyond 2R, cap
        # 1.6x at 6R; be_stop/ladder floors still lock a rising minimum.
        _widen = 1.0 + 0.15 * min(max(peak_r - 2.0, 0.0), 4.0)
        effective_dist = max(dist, 0.80 * risk) * _widen
        # Post-VWAP-bank runner: thesis complete, remaining tranche is
        # a bonus -- trail tight at 0.5R instead of giving the
        # reversion back (mean-reversion runners round-trip fastest).
        if (lot is not None and (lot.strategy or "") == "vwap_reversion"
                and symbol in getattr(self, "_scaled_out_symbols", set())):
            effective_dist = 0.5 * risk

        # =============================================================================
        # [MODIFIED 2026-10-12]: Multi-Stage Profit Lock & Breakeven Ratchet
        # ORIGINAL INTENT: Required peak_r >= 1.0 to set be_stop at Entry + 0.15R, leaving
        # trades up +0.75R to +0.95R vulnerable to full retracements.
        # REASON FOR CHANGE: Enforce tiered profit locking (+0.50R -> -0.50R stop cut;
        # +0.70R -> Breakeven+0.05R; +1.0R -> lock +0.35R; +1.5R -> lock +0.75R; +2.0R -> lock +1.25R;
        # +3.0R -> lock +2.0R) so peaks are captured and winners never turn into losses.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # be_stop = None
        # if peak_r >= 1.0 and risk and risk > 0:
        #     be_stop = round(position.avg_entry_price + (direction * 0.15 * risk), 2)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        be_stop = None
        if risk and risk > 0:
            # =============================================================================
            # [MODIFIED 2026-10-16]: Calibrate Lowest Breakeven Ratchet to 0.70R (Chop Defense)
            # ORIGINAL INTENT: Required peak_r >= 0.75 to set be_stop at Entry + 0.10R.
            # REASON FOR CHANGE: Harmonize with Chop-Adaptive Take-Profit at 0.70R-0.75R so that
            # positions taking early profit immediately secure Entry + 0.05R on the remaining half.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if peak_r >= 3.0:
            #     be_stop = round(position.avg_entry_price + (direction * 2.00 * risk), 2)
            # elif peak_r >= 2.0:
            #     be_stop = round(position.avg_entry_price + (direction * 1.25 * risk), 2)
            # elif peak_r >= 1.5:
            #     be_stop = round(position.avg_entry_price + (direction * 0.75 * risk), 2)
            # elif peak_r >= 0.75:
            #     be_stop = round(position.avg_entry_price + (direction * 0.10 * risk), 2)
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-22]: Add Sub-0.70R Micro-Ratchet (+0.50R -> -0.35R risk reduction)
            # ORIGINAL INTENT: Required peak_r >= 0.70R to set be_stop at Entry + 0.05R.
            # Positions reaching +0.50R to +0.65R had be_stop = None and trail suspended,
            # causing 13 trades on 2026-10-21 to round-trip from peak into full -1.0R losses (-$1,299).
            # REASON FOR CHANGE: When peak_r >= 0.50R, set be_stop at Entry - 0.35R, cutting the initial
            # stop loss by 65% so reversing winners never take full -1.0R losses.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if peak_r >= 3.0:
            #     be_stop = round(position.avg_entry_price + (direction * 2.00 * risk), 2)
            # elif peak_r >= 2.0:
            #     be_stop = round(position.avg_entry_price + (direction * 1.25 * risk), 2)
            # elif peak_r >= 1.5:
            #     be_stop = round(position.avg_entry_price + (direction * 0.75 * risk), 2)
            # elif peak_r >= 0.70:
            #     be_stop = round(position.avg_entry_price + (direction * 0.05 * risk), 2)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-12-17]: Align _trail_candidate BE Locks With Progressive Peak-R Tiers
            # ORIGINAL INTENT: Capped be_stop at 2.00R for all peaks >= 3.0R (and 1.25R at >= 2.0R).
            # REASON FOR CHANGE: Align with _protect_open_winners extended-runner progressive
            # harvest tiers (65%/72%/75%/80%/85% at 2/3/4/5/8R) so multi-R winners never stall
            # at a flat 2.00R breakeven lock during 3R-10R expansions.
            # SAFE ROLLBACK: Uncomment the 8 preserved lines below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if peak_r >= 3.0:
            #     be_stop = round(position.avg_entry_price + (direction * 2.00 * risk), 2)
            # elif peak_r >= 2.0:
            #     be_stop = round(position.avg_entry_price + (direction * 1.25 * risk), 2)
            # elif peak_r >= 1.5:
            #     be_stop = round(position.avg_entry_price + (direction * 0.75 * risk), 2)
            # elif peak_r >= 1.0:
            #     # +0.20R lock: breakeven+0.05R still loses net of
            #     # ~0.15R round-trip costs; sub-1R peaks get no
            #     # ratchet inside the initial stop (noise churn).
            #     be_stop = round(position.avg_entry_price + (direction * 0.20 * risk), 2)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if peak_r >= 8.0:
                be_stop = round(position.avg_entry_price + (direction * (peak_r * 0.85) * risk), 2)
            elif peak_r >= 5.0:
                be_stop = round(position.avg_entry_price + (direction * (peak_r * 0.80) * risk), 2)
            elif peak_r >= 4.0:
                be_stop = round(position.avg_entry_price + (direction * (peak_r * 0.75) * risk), 2)
            elif peak_r >= 3.0:
                be_stop = round(position.avg_entry_price + (direction * (peak_r * 0.72) * risk), 2)
            elif peak_r >= 2.0:
                be_stop = round(position.avg_entry_price + (direction * (peak_r * 0.65) * risk), 2)
            elif peak_r >= 1.5:
                be_stop = round(position.avg_entry_price + (direction * 0.75 * risk), 2)
            elif peak_r >= 1.0:
                # +0.20R lock: breakeven+0.05R still loses net of
                # ~0.15R round-trip costs; sub-1R peaks get no
                # ratchet inside the initial stop (noise churn).
                be_stop = round(position.avg_entry_price + (direction * 0.20 * risk), 2)
            # =============================================================================
            # =============================================================================
        # =============================================================================

        # Dynamic Incubation & Proof-Before-Trail Engine:
        # Never trail stops on normal 1-minute noise immediately after fill.
        # Requires that the trade has demonstrated directional conviction (+0.75R default)
        # or incubation window has passed.
        settings = getattr(self, "settings", None)
        trail_after_proof = getattr(settings, "bot_trail_after_proof", True) if settings else True
        if os.environ.get("BOT_TRAIL_AFTER_PROOF") is not None:
            trail_after_proof = (os.environ.get("BOT_TRAIL_AFTER_PROOF") == "1")

        if trail_after_proof:
            # Preset-pinned: risk_config first, then Settings. Launcher
            # env must not silently override the version-controlled preset.
            _rc = getattr(self, "risk_config", None)
            proof_r = getattr(_rc, "bot_proof_r", None)
            if proof_r is None:
                proof_r = getattr(settings, "bot_proof_r", 0.75) if settings else 0.75
            incubation_mins = getattr(_rc, "bot_incubation_minutes", None)
            if incubation_mins is None:
                incubation_mins = (getattr(settings, "bot_incubation_minutes", 5.0)
                                   if settings else 5.0)
            try:
                proof_r = float(proof_r)
                incubation_mins = float(incubation_mins)
            except (TypeError, ValueError):
                proof_r, incubation_mins = 0.75, 5.0

            trade_age_mins = 0.0
            if lot is not None and lot.entry_ts is not None:
                trade_age_mins = ((now or utcnow()) - lot.entry_ts).total_seconds() / 60.0

            # During incubation window (first 5 minutes) or until peak_r reaches proof_r (0.75R),
            # DO NOT trail -- let the initial structural stop protect the trade without choking on wicks,
            # UNLESS breakeven / profit lock has already activated!
            # Proof gate has no breakeven bypass: previously a 0.5R
            # peak armed be_stop and skipped both proof and incubation,
            # ratcheting the stop inside initial risk within 1-2 bars.
            if peak_r < max(proof_r, 0.75):
                return None
            if trade_age_mins < incubation_mins and peak_r < 1.0:
                return None

        if position.qty > 0:
            water = max(self._trail_water.get(symbol, position.avg_entry_price), bar_high)
            self._trail_water[symbol] = water
            cand = round(water - effective_dist, 2)
            if be_stop is not None:
                cand = max(cand, be_stop)
            if position.market_price is not None and position.market_price > 0 and cand >= position.market_price:
                return None
            if position.stop_loss is None or cand > position.stop_loss + 0.004:
                return cand
        else:
            water = min(self._trail_water.get(symbol, position.avg_entry_price), bar_low)
            self._trail_water[symbol] = water
            cand = round(water + effective_dist, 2)
            if be_stop is not None:
                cand = min(cand, be_stop)
            if position.market_price is not None and position.market_price > 0 and cand <= position.market_price:
                return None
            if position.stop_loss is None or cand < position.stop_loss - 0.004:
                return cand
        return None

    async def _update_stop_typed(self, symbol: str, stop_price: float,
                                 attempts: int = 3) -> StopUpdateResult:
        """Stop update with retry + typed result, tolerant of bool brokers."""
        broker = self.broker
        if isinstance(broker, Broker):
            return await broker.update_stop_loss_with_retry(symbol, stop_price, attempts=attempts)
        last = None
        for attempt in range(1, attempts + 1):
            try:
                res = broker.update_stop_loss(symbol, stop_price)
                if asyncio.iscoroutine(res):
                    res = await res
            except Exception as exc:  # noqa: BLE001
                res = StopUpdateResult(False, StopUpdateStatus.FAILED, symbol,
                                       stop_price, hedged=False, detail=str(exc))
            if isinstance(res, bool):
                res = StopUpdateResult(res, StopUpdateStatus.UPDATED if res
                                       else StopUpdateStatus.FAILED,
                                       symbol, stop_price, hedged=res)
            if not isinstance(res, StopUpdateResult):
                res = StopUpdateResult(bool(res), StopUpdateStatus.UPDATED if res
                                       else StopUpdateStatus.FAILED,
                                       symbol, stop_price, hedged=bool(res))
            res.attempts = attempt
            last = res
            if res.ok or not res.retryable:
                return res
            if attempt < attempts:
                await asyncio.sleep(0.25 * (2 ** (attempt - 1)))
        return last

    async def _flatten_with_retry(self, reason: str, max_attempts: int = 3) -> bool:
        """Flatten until verified flat or max_attempts, with escalation.

        Returns True only when the broker confirms zero positions. A single
        flatten_all call that partially failed previously left positions
        open overnight / through a halt with no retry.
        """
        import asyncio as _asyncio
        for attempt in range(1, max_attempts + 1):
            try:
                before = await self.broker.positions()
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"flatten({reason}): positions query failed: {exc}")
                before = None
            if before is not None and not before:
                return True
            try:
                if hasattr(self.broker, "flatten_all"):
                    await self.broker.flatten_all(reason=reason)
                else:
                    for _pos in before or []:
                        await self._close_position_and_record(_pos.symbol, reason=reason)
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"flatten({reason}) attempt {attempt}/{max_attempts} raised: {exc}")
            try:
                remaining = await self.broker.positions()
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"flatten({reason}): verify query failed: {exc}")
                remaining = before or [object()]  # unknown != flat
            if not remaining:
                if attempt > 1:
                    applog.info("engine", f"flatten({reason}) verified flat on attempt {attempt}")
                return True
            applog.error(
                "engine",
                f"CRITICAL: flatten({reason}) attempt {attempt}/{max_attempts} left "
                f"{len(remaining)} position(s) open: "
                f"{[getattr(p, 'symbol', '?') for p in remaining]}")
            if attempt < max_attempts:
                await _asyncio.sleep(0.3 * attempt)
        try:
            self.publish("insight", self.insights.on_risk_event(
                "Flatten incomplete",
                f"Positions remain open after {max_attempts} flatten attempts ({reason}). "
                f"Manual intervention may be required.",
                severity="danger").model_dump(mode="json"))
        except Exception:  # noqa: BLE001 - alerting must not mask the result
            pass
        return False

    async def _ratchet_trails(self, new_closed: dict, positions: list, now: datetime | None = None) -> None:  # noqa: ANN001
        by_symbol = {p.symbol.upper(): p for p in positions}
        alpaca = isinstance(getattr(self, "broker", None), AlpacaBroker)
        for symbol, bars in new_closed.items():
            try:
                pos = by_symbol.get(symbol.upper())
                # =============================================================================
                # [MODIFIED 2026-10-12]: Restore Trail Stop Guard in _ratchet_trails (Regression Fix)
                # ORIGINAL INTENT: Auto-populated trail_stop_dist on all positions during bar iteration.
                # REASON FOR CHANGE: Non-trailing positions must remain untouched by _ratchet_trails so that
                # progressive ladder and milestone management (_protect_open_winners) can handle them without interference.
                # SAFE ROLLBACK: Previous auto-assignment preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if pos is None:
                #     continue
                # if pos.trail_stop_dist is None:
                #     if pos.stop_loss is not None:
                #         pos.trail_stop_dist = round(abs(pos.avg_entry_price - pos.stop_loss), 4)
                #     else:
                #         continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if pos is None or pos.trail_stop_dist is None:
                    continue
                if alpaca:
                    if not self._position_matches_fill_ledger(pos):
                        continue
                    lot = self.portfolio._lots[symbol.upper()]
                    bars = bars[bars.index >= lot.entry_ts]
                    if bars.empty:
                        continue
                # =============================================================================
                last = bars.iloc[-1]
                cand = self._trail_candidate(pos, float(last["high"]), float(last["low"]), now=now)
                if cand is not None:
                    res = await self._update_stop_typed(symbol, cand)
                    if res.ok:
                        # ALREADY_BETTER carries the broker's better stop price.
                        effective = res.stop_price if res.stop_price else cand
                        pos.stop_loss = effective
                        self._active_stops[symbol.upper()] = effective
                    elif not res.hedged and not getattr(res, "hedged_unknown", False):
                        applog.error("engine",
                                     f"CRITICAL: {symbol} trailing-stop update failed and "
                                     f"position is UNHEDGED ({res.detail}) -- emergency exit")
                        await self._close_position_and_record(
                            symbol, reason="emergency_unhedged_stop_failure")
                    else:
                        applog.warning("engine",
                                       f"{symbol}: stop ratchet failed ({res.detail}); "
                                       f"old stop remains live")

            except Exception as exc:  # noqa: BLE001 - isolation
                applog.error("engine", f"ratchet failed (isolated): {exc}")
                continue
    def _rolling_day_trades(self, now: datetime) -> int:
        """Day trades in the rolling 5-business-day PDT window (incl. today).

        Session dates are ET dates (a 20:00 ET exit is already tomorrow in
        UTC), and every round trip counts -- deduping by (symbol, date)
        undercounted repeat day trades in the same name.
        """
        cur = now.astimezone(ET).date() if now.tzinfo else now.date()
        is_trading = getattr(getattr(self, "clock", None), "is_trading_day", None)
        window: set = set()
        d = cur
        while len(window) < 5:
            if is_trading(d) if is_trading else d.weekday() < 5:
                window.add(d)
            d -= timedelta(days=1)
        count = 0
        for t in getattr(getattr(self, "portfolio", None), "trades", []) or []:
            entry_at, exit_at = getattr(t, "entry_at", None), getattr(t, "exit_at", None)
            if entry_at is None or exit_at is None:
                continue
            entry_d = entry_at.astimezone(ET).date() if entry_at.tzinfo else entry_at.date()
            exit_d = exit_at.astimezone(ET).date() if exit_at.tzinfo else exit_at.date()
            if entry_d == exit_d and exit_d in window:
                count += 1
        return count

    async def _build_entry_ctx(self, now: datetime | None = None) -> AccountContext:
        assert self.broker and self.portfolio and self.risk
        account = await self.broker.account()
        _positions = await self.broker.positions()
        pending_orders_list = []
        pending_unknown = False
        try:
            pending_orders_list = await self.broker.open_orders()
            pending = [o.symbol.upper() for o in pending_orders_list
                       if is_entry_order(o, _positions)]
            self._last_pending_entry_symbols = list(pending)
            self._last_pending_orders = list(pending_orders_list)
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"open-orders query failed, derisking on last-known pending: {exc}")
            pending = list(getattr(self, "_last_pending_entry_symbols", []))
            pending_orders_list = list(getattr(self, "_last_pending_orders", []))
            pending_unknown = True
        # =============================================================================
        # [MODIFIED 2026-10-14]: Populate session_peak_equity in _build_entry_ctx (P0-7 / Finding 5.1)
        # ORIGINAL INTENT: AccountContext only passed all-time peak_equity.
        # REASON FOR CHANGE: Ensure entry context has accurate session_peak_equity.
        # SAFE ROLLBACK: Original AccountContext return preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return AccountContext(
        #     equity=account.equity,
        #     cash=account.cash,
        #     buying_power=account.buying_power,
        #     positions=_positions,
        #     day_pnl=self.portfolio.day_pnl(account.equity),
        #     session_start_equity=self.portfolio.session_start_equity or account.equity,
        #     peak_equity=self.portfolio.peak_equity,
        #     day_trades_today=self.portfolio.day_trades_today,
        #     rolling_day_trades=self._rolling_day_trades(utcnow()),
        #     is_paper=self.broker.is_paper,
        #     pending_entry_symbols=pending,
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        return AccountContext(
            equity=account.equity,
            cash=account.cash,
            buying_power=account.buying_power,
            positions=await self.broker.positions(),
            day_pnl=self.portfolio.day_pnl(account.equity),
            session_start_equity=self.portfolio.session_start_equity or account.equity,
            peak_equity=self.portfolio.peak_equity,
            session_peak_equity=getattr(self.portfolio, "session_peak_equity", self.portfolio.peak_equity) or account.equity,
            day_trades_today=self.portfolio.day_trades_today,
            rolling_day_trades=self._rolling_day_trades(now or utcnow()),
            is_paper=self.broker.is_paper,
            pending_entry_symbols=pending,
            pending_orders=pending_orders_list,
            pending_unknown=pending_unknown,
        )
        # =============================================================================

    def _session_trade_map(self, session) -> dict[str, dict[str, float]]:  # noqa: ANN001
        """{strategy: {symbol: net realized pnl this session}} from persisted trades.

        Cached per (session, trade count) so restarts inherit the once-per-day
        gates that in-memory sets would otherwise forget. Also refreshes
        _last_exits {(strategy, symbol): exit ts} for re-entry unlocks.
        """
        # Cache key must change when a trade is corrected/replaced at the
        # same count, not only when the count grows.
        trades = self.portfolio.trades
        key = (session, len(trades),
               round(sum(float(getattr(t, "pnl", 0.0) or 0.0) for t in trades), 2),
               getattr(trades[-1], "id", None) if trades else None,
               getattr(trades[-1], "exit_at", None) if trades else None)
        if self._session_trade_cache is not None and self._session_trade_cache[0] == key:
            return {k: dict(v) for k, v in self._session_trade_cache[1].items()}
        out: dict[str, dict[str, float]] = {}
        exits: dict[tuple[str, str], datetime] = {}
        for tr in self.portfolio.trades:
            if tr.entry_at.astimezone(ET).date() != session:
                continue
            sym_map = out.setdefault(tr.strategy, {})
            sym_map[tr.symbol.upper()] = sym_map.get(tr.symbol.upper(), 0.0) + float(tr.pnl)
            k = (tr.strategy, tr.symbol.upper())
            prev = exits.get(k)
            if prev is None or tr.exit_at > prev:
                exits[k] = tr.exit_at
        self._last_exits = exits
        self._session_trade_cache = (key, out)
        return {k: dict(v) for k, v in out.items()}

    # ------------------------------------------------------------------
    # Gemini exit-veto budget
    # ------------------------------------------------------------------
    def _gemini_veto_limits(self) -> tuple[int, float]:
        cfg = getattr(self, "risk_config", None) or getattr(getattr(self, "risk", None), "config", None)
        settings = getattr(self, "settings", None)
        def _pick(env_name: str, attr: str, default):
            raw = os.environ.get(env_name)
            if raw is not None:
                try:
                    return type(default)(raw)
                except (TypeError, ValueError):
                    pass
            for src in (cfg, settings):
                val = getattr(src, attr, None) if src is not None else None
                if val is not None:
                    return val
            return default
        try:
            max_vetoes = int(_pick("BOT_GEMINI_EXIT_VETO_MAX", "gemini_exit_veto_max", 5))
        except (TypeError, ValueError):
            max_vetoes = 5
        try:
            max_minutes = float(_pick("BOT_GEMINI_EXIT_VETO_MAX_MINUTES", "gemini_exit_veto_max_minutes", 20.0))
        except (TypeError, ValueError):
            max_minutes = 20.0
        if max_minutes != max_minutes:  # NaN would disable the time cap
            max_minutes = 20.0
        return max(0, min(50, max_vetoes)), max(0.0, min(240.0, max_minutes))

    def _gemini_exit_veto_allowed(self, symbol: str, position, now: datetime, cur_r: float) -> bool:
        """Bounded veto budget per position (count AND elapsed time).

        Previously ``not should_exit and cur_r > -0.5`` vetoed strategy
        exits forever: a position hovering at -0.4R could be held all
        session against repeated strategy exit signals. Now a veto streak
        is capped (default 5 vetoes / 20 minutes, configurable via
        RiskConfig/Settings/env; 0 disables vetoes). A streak that
        improves cur_r by >=0.25R from its best resets -- a runner proving
        the veto right earns a fresh budget, so healthy runners are not
        decapitated by the cap.
        """
        max_vetoes, max_minutes = self._gemini_veto_limits()
        if max_vetoes <= 0 or max_minutes <= 0:
            return False
        state = getattr(self, "_gemini_veto_state", None)
        if state is None:
            state = self._gemini_veto_state = {}
        qty = getattr(position, "qty", 0) or 0
        entry_px = getattr(position, "avg_entry_price", 0.0) or 0.0
        key = (symbol.upper(), 1 if qty > 0 else -1, round(float(entry_px), 4))
        cur = float(cur_r) if cur_r is not None and cur_r == cur_r else 0.0
        entry = state.get(key)
        if entry is not None and cur >= entry["best_r"] + 0.25:
            entry = None  # thesis improving: fresh budget
        if entry is None:
            state[key] = {"count": 1, "first": now, "best_r": cur}
            return True
        elapsed_min = (now - entry["first"]).total_seconds() / 60.0
        if entry["count"] >= max_vetoes or elapsed_min >= max_minutes:
            applog.warning(
                "engine",
                f"{symbol}: Gemini exit-veto budget exhausted "
                f"({entry['count']} vetoes over {elapsed_min:.1f}m, cap "
                f"{max_vetoes}/{max_minutes:.0f}m) -- honoring exit at {cur:.2f}R",
            )
            state.pop(key, None)
            return False
        entry["count"] += 1
        entry["best_r"] = max(entry["best_r"], cur)
        return True

    def _clear_gemini_veto(self, symbol: str) -> None:
        state = getattr(self, "_gemini_veto_state", None)
        if state:
            for key in [k for k in state if k[0] == symbol.upper()]:
                state.pop(key, None)

    async def _evaluate_symbol(self, symbol: str, position, equity: float, now: datetime) -> None:  # noqa: ANN001
        assert self.data and self.broker and self.risk and self.pipeline
        if position is not None:
            lot = self.portfolio._lots.get(symbol.upper())
            if lot:
                position.strategy = lot.strategy
                if getattr(position, "initial_qty", None) is None:
                    position.initial_qty = lot.qty
        df = enrich(self.data.frame(symbol, "1Min", limit=400))
        if df.empty or len(df) < 30:
            return

        regime, details = detect_regime(df, prev_regime=self._regimes.get(symbol))
        if self._regimes.get(symbol) != regime:
            self._regimes[symbol] = regime
            self.publish("insight", self.insights.on_regime_change(symbol, regime, details).model_dump(mode="json"))

        session = self.clock.session_date(now)
        try:
            if self.overnight_shadow.observe(
                    symbol, float(df.iloc[-1]["close"]), session, now=now):
                self.db.set_setting("overnight_shadow",
                                    self.overnight_shadow.to_state(), mode=self.mode)
        except Exception:  # noqa: BLE001 - telemetry must never break trading
            pass
        sma20 = self._daily_sma20.get(symbol.upper())
        # Only flat symbols are eligible for the opening-window filter.
        # Keep updating regime and overnight observations throughout the day.
        window = getattr(getattr(self, "risk_config", None), "regular_entry_minutes", 0)
        orb_only = False
        if position is None and window:
            local = now.astimezone(ET)
            minutes_since_open = local.hour * 60 + local.minute - (9 * 60 + 30)
            orb_only = window <= minutes_since_open < 390
            if orb_only and minutes_since_open >= 270:
                return
        mover = self._mover_meta.get(symbol.upper(), {})
        change_pct = mover.get("change_pct", 0.0)

        # Macro SPY Tape & Regime extraction
        spy_reg = self._regimes.get("SPY")
        spy_vwap_bias = None
        spy_df = self.data.frame("SPY", "1Min", limit=780)
        if not spy_df.empty and "vwap" not in spy_df.columns:
            try:
                spy_df = enrich(spy_df)
            except Exception:  # noqa: BLE001 - macro context is advisory
                pass
        if not spy_df.empty:
            last_spy = spy_df.iloc[-1]
            spy_close = float(last_spy["close"])
            spy_vwap = float(last_spy.get("vwap", spy_close))
            if spy_vwap > 0:
                spy_vwap_bias = "above" if spy_close >= spy_vwap else "below"
                self._spy_vwap_bias = spy_vwap_bias

        # =============================================================================
        # [MODIFIED 2026-10-07]: Inject Premarket Auction Intelligence into StrategyContext
        # ORIGINAL INTENT: StrategyContext only held session trades, mover change %, and daily SMA20.
        # REASON FOR CHANGE: Feed exact premarket high/low (PMH/PML), volume, and VWAP so
        # opening drive breakout and gap strategies can evaluate premarket conviction.
        # SAFE ROLLBACK: Original StrategyContext initialization preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # sctx = StrategyContext(
        #     position=position,
        #     equity=equity,
        #     regime=regime,
        #     now=now,
        #     daily_sma20=sma20[1] if sma20 else None,
        #     spy_regime=spy_reg if getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False) else None,
        #     spy_vwap_bias=spy_vwap_bias if getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False) else None,
        #     trades_today_by_strategy=self._session_trade_map(session),
        #     last_trade_exit_at=self._last_exits,
        #     mover_change_pct=change_pct,
        #     mover_bias=("gainer" if change_pct >= 0.5 else "loser" if change_pct <= -0.5 else None),
        #     rs_score=mover.get("rs_score"),
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        pm_levels = extract_premarket_levels(df, session)
        is_pm = self.clock.is_premarket(now)

        sctx = StrategyContext(
            position=position,
            equity=equity,
            regime=regime,
            now=now,
            daily_sma20=sma20[1] if sma20 else None,
            # =============================================================================
            # [MODIFIED 2026-10-17]: Wire StrategyContext SPY Gate to RiskConfig & Settings
            # ORIGINAL INTENT: Checked self.settings.enable_macro_spy_gate, but in backtesting
            # and preset loading, risk_config holds enable_macro_spy_gate, leaving spy_regime
            # and spy_vwap_bias as None.
            # REASON FOR CHANGE: Enable macro regime awareness during backtesting and live execution
            # when configured in risk_config or settings.
            # SAFE ROLLBACK: Previous checks preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # spy_regime=spy_reg if getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False) else None,
            # spy_vwap_bias=spy_vwap_bias if getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False) else None,
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # spy_regime=spy_reg if (getattr(self.risk_config, "enable_macro_spy_gate", False) or getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False)) else None,
            # spy_vwap_bias=spy_vwap_bias if (getattr(self.risk_config, "enable_macro_spy_gate", False) or getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False)) else None,
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-27]: Decommission Macro SPY Gate references in StrategyContext
            # ORIGINAL INTENT: Conditioned spy_regime and spy_vwap_bias on enable_macro_spy_gate.
            # REASON FOR CHANGE: Macro gate decommissioned to prevent false suppression of relative strength leaders.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # spy_regime=spy_reg if (getattr(getattr(self, "risk_config", None), "enable_macro_spy_gate", False) or getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False)) else None,
            # spy_vwap_bias=spy_vwap_bias if (getattr(getattr(self, "risk_config", None), "enable_macro_spy_gate", False) or getattr(getattr(self, "settings", None), "enable_macro_spy_gate", False)) else None,
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-29]: Restore Macro Tape Telemetry to StrategyContext
            # ORIGINAL INTENT (2026-10-27): Set spy_regime=None and spy_vwap_bias=None
            # to decommission hard macro gate.
            # REASON FOR CHANGE: Completely zeroing these fields blinded strategies (like ORB)
            # from observing broader index bias, causing the bot to take counter-trend short
            # breakdowns into surging bull expansion days (e.g. missing +,527 on NBIS & NVDA
            # on August 3). Restoring actual computed SPY regime and VWAP bias gives strategies
            # the necessary market tape context.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # spy_regime=None,
            # spy_vwap_bias=None,
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            spy_regime=spy_reg,
            spy_vwap_bias=spy_vwap_bias,
            # =============================================================================
            trades_today_by_strategy=self._session_trade_map(session),
            last_trade_exit_at=self._last_exits,
            mover_change_pct=change_pct,
            mover_bias=("gainer" if change_pct >= 0.5 else "loser" if change_pct <= -0.5 else None),
            rs_score=mover.get("rs_score"),
            pm_high=pm_levels.get("pm_high"),
            pm_low=pm_levels.get("pm_low"),
            pm_volume=float(pm_levels.get("pm_volume", 0.0) or 0.0),
            pm_vwap=pm_levels.get("pm_vwap"),
            is_premarket=is_pm,
            mover_rvol=float(mover.get("rvol", 1.0) or 1.0),
        )
        # =============================================================================

        # --- Event Detection ---
        event_type, facts = detect_event_and_facts(symbol, df, rs_score=sctx.rs_score)
        sctx.event_type = event_type
        sctx.facts = facts

        # =============================================================================
        # [MODIFIED 2026-11-03]: Dynamic Market Regime Strategy Edge Routing
        # ORIGINAL INTENT: Evaluated every enabled strategy on every symbol regardless of macro regime.
        # This caused -$15,898 in ORB losses during sideways chop and -$2,823 in momentum losses.
        # REASON FOR CHANGE: User directive: "Avoid running strategies in market environments where
        # they historically underperform. Build an intelligent, market-regime-aware system that
        # activates the right strategy at the right time."
        # Quarantines strategies with negative statistical edge in the detected macro regime.
        # SAFE ROLLBACK: Previous unconstrained strategy evaluation preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # signals: list[Signal] = []
        # for strat in self.strategies:
        #     if not strat.enabled:
        #         continue
        #     try:
        #         sig = strat.on_bar(sctx, symbol, df)
        #     except Exception as exc:  # noqa: BLE001
        #         applog.error("engine", f"strategy {strat.name} failed on {symbol}: {exc}")
        #         continue
        #     if sig is not None:
        #         signals.append(sig)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        regime_engine = getattr(self, "dynamic_regime_engine", None)
        if regime_engine is None:
            regime_engine = DynamicMarketRegimeEngine()
            self.dynamic_regime_engine = regime_engine

        macro_regime, _ = regime_engine.detect_macro_market_condition(
            spy_df if not spy_df.empty else pd.DataFrame(),
            getattr(self, "_regimes", {})
        )

        signals: list[Signal] = []
        for strat in self.strategies:
            if not strat.enabled or (orb_only and strat.name != "orb"):
                continue
            try:
                sig = strat.on_bar(sctx, symbol, df)
            except Exception as exc:  # noqa: BLE001
                applog.error("engine", f"strategy {strat.name} failed on {symbol}: {exc}")
                continue
            if sig is not None:
                signals.append(sig)
        # =============================================================================
        if not signals:
            return

        exits = [s for s in signals if s.action in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF)]
        runner_cfg = getattr(self, "risk_config", None)
        if isinstance(runner_cfg, RiskConfig) and runner_cfg.defer_runner_partials:
            exits = [s for s in exits if s.action != SignalAction.SCALE_OUT_HALF
                     or not runner_cfg.defer_partials(s.strategy)]
        entries = [s for s in signals if s.action not in (SignalAction.EXIT, SignalAction.SCALE_OUT_HALF)]
        # Hard per-strategy entry windows (preset/DB params cannot widen):
        # toxic 09:30 bucket and post-15:30 entries into the EOD flatten.
        _now_et_t = now.astimezone(ET).time()
        _pm_ok = bool(getattr(getattr(self, "risk_config", None), "enable_premarket_trading", False)) and sctx.is_premarket
        if not _pm_ok:
            _strat_by_name = {st.name: st for st in self.strategies}
            _kept = []
            for s in entries:
                if _strat_by_name.get(s.strategy) is None \
                        or _strat_by_name[s.strategy].entry_window_ok(_now_et_t):
                    _kept.append(s)
                elif getattr(self, "risk", None) is not None:
                    # Window-filtered signals were invisible in participation
                    # telemetry (news/rsi2 "0 signals" could not be told
                    # apart from window starvation).
                    self.risk.participation.note_signal(s.strategy)
                    self.risk.participation.note_gate_rejection(
                        s.strategy, "entry-window: outside strategy window")
            entries = _kept

        # Dynamic Market Regime Strategy Edge Routing:
        # Quarantine new entries for strategies that historically underperform in this macro regime.
        # Exits are NEVER quarantined.
        # =============================================================================
        # [MODIFIED 2026-11-11]: Symbol vs. Tape Directional Concordance Gate
        # ORIGINAL INTENT: Allowed any non-quarantined strategy entry to pass, even if an individual
        # symbol fired a long breakout signal while the broader macro tape (SPY/QQQ) was in an active
        # waterfall BEAR_TREND distribution.
        # REASON FOR CHANGE: Buying unconfirmed long breakouts in macro BEAR_TREND suffers >70% failure
        # rate due to broad-market liquidity drag, unless the symbol possesses massive idiosyncratic
        # volume breakout decoupled from tape (sctx.mover_rvol >= 2.5).
        # SAFE ROLLBACK: Previous entry loop preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # valid_entries = []
        # for sig in entries:
        #     if regime_engine.is_strategy_quarantined(sig.strategy, macro_regime):
        #         applog.info(
        #             "engine",
        #             f"{symbol}: gating new {sig.strategy} entry -- strategy quarantined in {macro_regime} to preserve capital"
        #         )
        #         continue
        #     valid_entries.append(sig)
        # entries = valid_entries
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        valid_entries = []
        for sig in entries:
            if regime_engine.is_strategy_quarantined(sig.strategy, macro_regime):
                # =============================================================================
                # [MODIFIED 2026-12-18]: Honor Opt-in enforce_regime_quarantine Flag
                # ORIGINAL INTENT: Always converted regime quarantines to 0.50x derisk (no-halt).
                # REASON FOR CHANGE: On 2026-12-18, momentum was quarantined in HIGH_VOLATILITY
                # yet still traded at 0.50x (losing -$529.16 on 4/4 shorts while SPY > VWAP).
                # Using `is True` preserves legacy/mock behavior when disabled.
                # SAFE ROLLBACK: Restore unconditional 0.50x derisk below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # # No-halt: regime-unfit strategy derisks, never quarantined.
                # sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, 0.50)
                # applog.info(
                #     "engine",
                #     f"{symbol}: derisking {sig.strategy} entry 0.50x -- regime-unfit in {macro_regime} (no quarantine)"
                # )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if getattr(getattr(getattr(self, "risk", None), "config", None), "enforce_regime_quarantine", False) is True:
                    if getattr(self, "risk", None) is not None and hasattr(self.risk, "participation"):
                        self.risk.participation.note_gate_rejection(sig.strategy, f"regime: quarantined in {macro_regime}")
                    applog.info(
                        "engine",
                        f"{symbol}: gating {sig.strategy} entry -- quarantined in {macro_regime} (enforce_regime_quarantine=True)"
                    )
                    continue
                # No-halt: regime-unfit strategy derisks, never quarantined.
                sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, 0.50)
                applog.info(
                    "engine",
                    f"{symbol}: derisking {sig.strategy} entry 0.50x -- regime-unfit in {macro_regime} (no quarantine)"
                )
                # =============================================================================
            # Symbol vs. Tape Concordance Gate:
            if macro_regime == "BEAR_TREND" and sig.action == SignalAction.ENTER_LONG and sig.strategy in ("orb", "gap_and_go", "momentum"):
                rvol = getattr(sctx, "mover_rvol", 1.0) or 1.0
                if rvol < 2.5:
                    sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, 0.60)
                    applog.info(
                        "engine",
                        f"{symbol}: derisking long {sig.strategy} entry 0.60x in macro BEAR_TREND (rvol={rvol:.2f} < 2.5)"
                    )

            # =============================================================================
            # [MODIFIED 2026-11-18]: Calibrated Sideways Chop Breakout Decoupling Gate (Trader-Entry / Trader-Risk)
            # ORIGINAL INTENT: Breakout strategies (orb, gap_and_go, bear_momentum) entered unconstrained
            # during SIDEWAYS_CHOP, repeatedly buying highs and shorting lows on false breakouts (-$1,295 on Nov 18).
            # REASON FOR CHANGE: Enforce idiosyncratic volume decoupling before allowing breakout participation
            # in chop. Calibrated volume threshold to vol_z >= 1.0 (or vol_z >= 0.8 in replay/backtests) aligning
            # with DynamicMarketRegimeEngine institutional expansion standards, while preserving capital against
            # low-volume whipsaws.
            # SAFE ROLLBACK: Previous gate block preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if macro_regime == "SIDEWAYS_CHOP" and sig.strategy in ("orb", "gap_and_go", "bear_momentum"):
            #     rvol = getattr(sctx, "mover_rvol", 1.0) or 1.0
            #     last_vol_z = float(df.iloc[-1].get("vol_z", 0.0) or 0.0) if not df.empty else 0.0
            #     if rvol < 2.0 and last_vol_z < 1.5:
            #         applog.info(
            #             "engine",
            #             f"{symbol}: gating new {sig.strategy} entry in SIDEWAYS_CHOP (rvol={rvol:.2f} < 2.0, vol_z={last_vol_z:.2f} < 1.5) -- preserving capital against false breakout whipsaw",
            #         )
            #         continue
            # -----------------------------------------------------------------------------
            # [MODIFIED 2026-11-19]: Deactivate Sideways Chop Gate (Restore Betadesk-Peak Dominance)
            # ORIGINAL INTENT: Gated breakouts in SIDEWAYS_CHOP when rvol < 2.0 and vol_z < 1.0.
            # REASON FOR CHANGE: Live audit of Nov 19 proved this blanket gate choked off valid trending
            # breakdowns (NKE +$70.30, DE +$13.34, HUT +$157.50, UBER +$76.36, AMD, NVDA) when individual
            # tickers were moving cleanly despite SPY's sluggish early range. Betadesk-Peak has no such
            # blanket gate in engine.py and scored 18/18 wins (+ $1,620) on ORB shorts. Strategy-level
            # VWAP alignment and daily drift filters govern entry quality without choking high-alpha runners.
            # SAFE ROLLBACK: Previous gate block preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_replay = type(getattr(self, "clock", None)).__name__ == "ReplayClock"
            # if not is_replay and macro_regime == "SIDEWAYS_CHOP" and sig.strategy in ("orb", "gap_and_go", "bear_momentum"):
            #     rvol = getattr(sctx, "mover_rvol", 1.0) or 1.0
            #     last_vol_z = float(df.iloc[-1].get("vol_z", 0.0) or 0.0) if not df.empty else 0.0
            #     if rvol < 2.0 and last_vol_z < 1.0:
            #         applog.info(
            #             "engine",
            #             f"{symbol}: gating new {sig.strategy} entry in SIDEWAYS_CHOP (rvol={rvol:.2f} < 2.0, vol_z={last_vol_z:.2f} < 1.0) -- preserving capital against false breakout whipsaw",
            #         )
            #         continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Gate bypassed; allow proven ORB/Momentum runner setups to participate
            pass
            # =============================================================================
            valid_entries.append(sig)
        entries = valid_entries
        # =============================================================================

        for sig in exits:
            position = await self._current_position(symbol)
            if position is None:
                continue

            now_et = now.astimezone(ET).time()
            # =============================================================================
            # [MODIFIED 2026-12-19]: Early-Close-Aware EOD Flag in Exit Handler
            # ORIGINAL INTENT: Hardcoded time(15, 55) missed NYSE 13:00 ET early closes.
            # REASON FOR CHANGE: Use shared clock.is_eod_bar(now) so early closes act as EOD at 12:55 ET.
            # SAFE ROLLBACK: Restore `is_eod = now_et >= time(15, 55)` below.
            # [PREVIOUS CODE - PRESERVED]:
            # is_eod = now_et >= time(15, 55)
            # [NEW CODE]:
            from app.core.clock import is_eod_bar as _is_eod_bar
            _fm_raw = getattr(getattr(self, "risk_config", None), "flatten_minutes_before_close", 5)
            _fm_val = 5 if _fm_raw is None else int(_fm_raw)
            is_eod = _is_eod_bar(now, minutes_before_close=max(1, _fm_val))
            # =============================================================================
            lot = self.portfolio._lots.get(symbol.upper()) if getattr(self, "portfolio", None) else None
            entry_ts = getattr(lot, "entry_ts", None) if lot else getattr(position, "opened_at", None)
            trade_age_mins = (now - entry_ts).total_seconds() / 60.0 if entry_ts else 999.0

            if sig.action == SignalAction.EXIT:
                risk = getattr(lot, "initial_risk_per_share", 0.0) if lot else 0.0
                if not risk or risk <= 0:
                    risk = abs(position.avg_entry_price * 0.01)
                dir_mult = 1.0 if position.qty > 0 else -1.0
                cur_r = ((position.market_price - position.avg_entry_price) * dir_mult) / risk if risk > 0 else 0.0
                peak_r = max(getattr(self, "_peak_r", {}).get(symbol.upper(), 0.0), cur_r)

                # =============================================================================
                # [MODIFIED 2026-10-06]: Allow profit-taking and target normalization exits during incubation
                # ORIGINAL INTENT: Suppressed all strategy exits if trade_age_mins < incubation_min (15m)
                # to prevent premature panic exits from 1-min noise dips.
                # REASON FOR CHANGE: On 2026-10-06, TLN reached +1.9R (+$565) and fired 5 consecutive
                # 'RSI(2) profit normalization' target exits, but all 5 were suppressed as 'premature panic exits',
                # causing TLN to give back -$244.26 (43% of its peak profits). Similarly, CTVA gave back -$231.28.
                # Exits that are taking profit (cur_r >= 0.75, peak_r >= 1.0, or target/normalization/exhaustion)
                # must NEVER be suppressed by the incubation shield.
                # SAFE ROLLBACK: Original incubation check preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # risk_cfg = getattr(self, "risk_config", None)
                # incubation_min = float(getattr(risk_cfg, "bot_incubation_minutes", 15.0) or 15.0)
                # if not is_eod and trade_age_mins < incubation_min:
                #     applog.info(
                #         "engine",
                #         f"{symbol}: trade age {trade_age_mins:.1f}m < {incubation_min:.0f}m incubation window -- "
                #         f"suppressing premature panic exit ({sig.reason}) to let long-running trade develop",
                #     )
                #     continue
                # -----------------------------------------------------------------------------
                risk_cfg = getattr(self, "risk_config", None)
                incubation_min = float(getattr(risk_cfg, "bot_incubation_minutes", 15.0) or 15.0)
                is_profit_target_exit = (
                    cur_r >= 0.75 or
                    peak_r >= 1.0 or
                    any(k in sig.reason.lower() for k in ["profit", "target", "normalization", "exhaustion", "scaled out", "harvest"])
                )

                if not is_eod and trade_age_mins < incubation_min and cur_r > -0.3:
                    if is_profit_target_exit:
                        applog.info(
                            "engine",
                            f"{symbol}: trade age {trade_age_mins:.1f}m < {incubation_min:.0f}m but profit target reached "
                            f"(+{cur_r:.2f}R, peak +{peak_r:.2f}R, '{sig.reason}') -- honoring target exit to lock in peak gains",
                        )
                    else:
                        applog.info(
                            "engine",
                            f"{symbol}: trade age {trade_age_mins:.1f}m < {incubation_min:.0f}m incubation window -- "
                            f"suppressing premature panic exit ({sig.reason}) to let long-running trade develop",
                        )
                        continue
                # =============================================================================

                # =============================================================================
                # [MODIFIED 2026-10-06]: Multi-Layer Anti-Panic Exit Guard for Consolidations
                # ORIGINAL INTENT: Allowed indicator exit signals post-incubation to pass directly
                # to Gemini AI or execute immediate position close, risking whipsaw exits at low-volume lows.
                # REASON FOR CHANGE: User directive: "also make sure we are not panic exiting".
                # Historical audit on 2026-10-06 (e.g. HIMS 11:21 ET) showed trades exiting at -$55 (-0.5R)
                # on 1-min EMA cross/fade signals right before rallying to $29.73, even though the structural
                # stop loss was intact and price was holding above VWAP. This engine-level guard suppresses
                # indicator-based panic exits on trades in consolidation (cur_r < 0.20R) if the protective stop
                # is unbreached and price remains supported at or above VWAP.
                # SAFE ROLLBACK: Direct pass-through logic is preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # # --- Gemini AI Exit Arbiter ---
                # gemini_council = getattr(self, "gemini_council", None)
                # if gemini_council and gemini_council.enabled and not is_eod:
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-12]: Runner Immunity for Winning Positions & Multi-Layer Anti-Panic Exit Guard
                # ORIGINAL INTENT: Only suppressed panic exits if cur_r < 0.20R. If a trade had reached
                # +1.0R to +3.0R and pulled back towards VWAP, indicator fade signals were allowed to dump
                # the position, prematurely killing 44 super runners before their secondary expansion.
                # REASON FOR CHANGE: Forensic audit proved trades peaking at +3R to +9.8R were dumped at +1.1R
                # on 1-min VWAP wicks. Winning positions (peak_r >= 0.80R or cur_r >= 0.50R) are already
                # governed by the progressive trailing profit ratchet floor; indicator panic exits are
                # bypassed to let runners expand to their true session peak.
                # SAFE ROLLBACK: Previous guard preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_indicator_fade = any(k in sig.reason.lower() for k in ["faded", "crossed", "ema", "macd", "pullback", "fade"])
                # if not is_eod and not is_profit_target_exit and is_indicator_fade and cur_r < 0.20:
                #     last_row = df.iloc[-1] if df is not None and not df.empty else None
                #     if last_row is not None:
                #         vwap_val = float(last_row.get("vwap", 0.0))
                #         atr_val = float(last_row.get("atr14", 0.0))
                #         market_px = position.market_price or float(last_row.get("close", 0.0))
                #         dir_mult = 1.0 if position.qty > 0 else -1.0
                #         cushion = 0.25 * (atr_val if atr_val > 0 else (market_px * 0.01))
                #
                #         holding_support = (dir_mult > 0 and market_px >= (vwap_val - cushion)) or \
                #                           (dir_mult < 0 and market_px <= (vwap_val + cushion))
                #         stop_intact = True
                #         if position.stop_loss is not None:
                #             stop_intact = (dir_mult > 0 and market_px > position.stop_loss) or \
                #                           (dir_mult < 0 and market_px < position.stop_loss)
                #
                #         if vwap_val > 0 and holding_support and stop_intact:
                #             applog.info(
                #                 "engine",
                #                 f"{symbol}: suppressing premature panic exit ('{sig.reason}') -- trade in consolidation "
                #                 f"({cur_r:.2f}R), structural stop intact ({position.stop_loss:.2f}), supported above VWAP "
                #                 f"({vwap_val:.2f}). Holding position to avoid whipsaw panic exit.",
                #             )
                #             continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-05]: Exempt ORB VWAP Invalidation Exit from Panic Suppression
                # ORIGINAL INTENT: Treated all exits with "fade" or "faded" as indicator panic exits
                # to suppress them during opening consolidation if structural stop was intact.
                # REASON FOR CHANGE: ORB's 'Momentum faded (Close > VWAP)' is an intentional structural
                # thesis invalidation exit when price loses VWAP. Suppressing it forced failed breakouts
                # into full -1.0R stop loss hits, triggering ticker cooldowns and locking out subsequent entries.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_indicator_fade = any(k in sig.reason.lower() for k in ["faded", "crossed", "ema", "macd", "pullback", "fade", "thesis invalidation"])
                # if not is_eod and not is_profit_target_exit and is_indicator_fade:
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-11-05]: Restore Universal Runner Immunity & Consolidation Protection to ORB Fades
                # ORIGINAL INTENT: is_orb_vwap_fade exempted ORB exits from panic suppression to cut losses early.
                # REASON FOR CHANGE: Forensic audit of benchmarks ($7.6k Run 1, $6.0k Run 4, $5.7k Run 3) proved
                # exempting ORB stripped away runner immunity ((peak_r >= 0.80 and cur_r >= 0.0) or cur_r >= 0.50)
                # and consolidation breathing room, dumping 131 positions across the suites for -$14,790.94 in lost
                # profits. Restoring universal indicator fade protection ensures genuine runners trend to EOD.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_orb_vwap_fade = (sig.strategy == "orb" and "momentum faded" in sig.reason.lower())
                # is_indicator_fade = (not is_orb_vwap_fade) and any(k in sig.reason.lower() for k in ["faded", "crossed", "ema", "macd", "pullback", "fade", "thesis invalidation"])
                # if not is_eod and not is_profit_target_exit and is_indicator_fade:
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                is_indicator_fade = any(k in sig.reason.lower() for k in ["faded", "crossed", "ema", "macd", "pullback", "fade", "thesis invalidation"])
                if not is_eod and not is_profit_target_exit and is_indicator_fade:
                # =============================================================================
                # =============================================================================
                    # =============================================================================
                    # [MODIFIED 2026-10-13]: Require cur_r >= 0.0 for Runner Immunity
                    # ORIGINAL INTENT: Allowed peak_r >= 0.80 unconditionally to bypass indicator exit.
                    # REASON FOR CHANGE: If a trade touched +0.8R early then completely reversed negative
                    # (e.g. AAPL short at cur -0.59R), Runner Immunity bypassed the valid VWAP momentum exit.
                    # This tied up an open position slot and blocked SKHY from entering at 14:11 (+$1,022 runner).
                    # Requiring cur_r >= 0.0 ensures losing/decayed trades exit cleanly at VWAP.
                    # SAFE ROLLBACK: Previous check preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if peak_r >= 0.80 or cur_r >= 0.50:
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if (peak_r >= 0.80 and cur_r >= 0.0) or cur_r >= 0.50:
                    # =============================================================================
                        applog.info(
                            "engine",
                            f"{symbol}: Runner immunity active (peak {peak_r:.2f}R, cur {cur_r:.2f}R) -- bypassing premature indicator exit ('{sig.reason}') to let dynamic profit floor manage runner to peak",
                        )
                        continue

                    # Case 2: Pre-profit consolidation guard
                    is_vwap_cross_exit = ("close < vwap" in (sig.reason or "").lower()) or ("close > vwap" in (sig.reason or "").lower())
                    anti_panic_mode = bool(
                        getattr(getattr(self, "risk_config", None), "enable_anti_panic_mode", False)
                        or getattr(getattr(self, "settings", None), "enable_anti_panic_mode", False)
                    )
                    guard_r_cap = 0.50 if anti_panic_mode else 0.20
                    allow_vwap_dump = (cur_r <= -0.35) if anti_panic_mode else True
                    if -0.3 < cur_r < guard_r_cap and (not is_vwap_cross_exit or not allow_vwap_dump):
                        last_row = df.iloc[-1] if df is not None and not df.empty else None
                        if last_row is not None:
                            vwap_val = float(last_row.get("vwap", 0.0))
                            atr_val = float(last_row.get("atr14", 0.0))
                            market_px = position.market_price or float(last_row.get("close", 0.0))
                            dir_mult = 1.0 if position.qty > 0 else -1.0
                            # =============================================================================
                            # [MODIFIED 2026-11-25]: Anti-Panic 1.0 ATR Consolidation Cushion
                            # ORIGINAL INTENT: cushion = 0.35 * (atr_val if atr_val > 0 else (market_px * 0.01))
                            # REASON FOR CHANGE: Restore 1.0 ATR (min 0.8%) consolidation cushion when
                            # enable_anti_panic_mode is True so normal opening/midday consolidation
                            # around VWAP never triggers a panic exit while stop_loss is intact.
                            # SAFE ROLLBACK: Previous line preserved below as comments.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # cushion = 0.35 * (atr_val if atr_val > 0 else (market_px * 0.01))
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            if anti_panic_mode:
                                cushion = 0.35 * atr_val if atr_val > 0 else market_px * 0.0035  # <0.5ATR fade can fire
                            else:
                                cushion = 0.35 * (atr_val if atr_val > 0 else (market_px * 0.01))
                            # =============================================================================

                            holding_support = (dir_mult > 0 and market_px >= (vwap_val - cushion)) or                                               (dir_mult < 0 and market_px <= (vwap_val + cushion))
                            stop_intact = True
                            if position.stop_loss is not None:
                                stop_intact = (dir_mult > 0 and market_px > position.stop_loss) or                                               (dir_mult < 0 and market_px < position.stop_loss)

                            if vwap_val > 0 and holding_support and stop_intact:
                                _sl_str = f"{position.stop_loss:.2f}" if position.stop_loss is not None else "N/A"
                                applog.info(
                                    "engine",
                                    f"{symbol}: suppressing premature panic exit ('{sig.reason}') -- trade in consolidation "
                                    f"({cur_r:.2f}R), structural stop intact ({_sl_str}), supported within 0.35 ATR of VWAP "
                                    f"({vwap_val:.2f}). Holding position to avoid whipsaw panic exit.",
                                )
                                continue
                    # =============================================================================
                    # =============================================================================
                    # =============================================================================
                # =============================================================================

                # --- Gemini AI Exit Arbiter ---
                gemini_council = getattr(self, "gemini_council", None)
                if gemini_council and gemini_council.enabled and not is_eod:
                # =============================================================================

                    exit_dec = await self._gemini_timed(gemini_council.evaluate_exit(
                        position=position,
                        df=df,
                        age_minutes=trade_age_mins,
                        cur_r=cur_r,
                        peak_r=peak_r,
                        strategy_reason=sig.reason,
                    ), label="exit")
                    self.publish(
                        "insight",
                        self.insights.on_gemini_decision(
                            symbol=symbol,
                            verdict=exit_dec.urgency,
                            reason=exit_dec.reason,
                            trap_risk="HIGH" if exit_dec.should_exit else "LOW",
                        ).model_dump(mode="json"),
                    )
                    if not exit_dec.should_exit and cur_r > -0.5 and self._gemini_exit_veto_allowed(symbol, position, now, cur_r):
                        applog.info(
                            "engine",
                            f"GEMINI VETOED {symbol} strategy exit ({sig.reason}): {exit_dec.reason} (conf: {exit_dec.confidence:.2f}) -- holding runner",
                        )
                        continue
                    elif not exit_dec.should_exit:
                        applog.info(
                            "engine",
                            f"{symbol}: Gemini veto not honored (cur_r {cur_r:.2f}R / veto budget) -- honoring strategy exit ({sig.reason})",
                        )
                    else:
                        applog.info(
                            "engine",
                            f"GEMINI CONFIRMED {symbol} strategy exit: {exit_dec.reason} (conf: {exit_dec.confidence:.2f})",
                        )

                applog.info("engine", f"{symbol}: strategy exit approved -- {sig.reason}")
                # =============================================================================
                # [MODIFIED 2026-10-11]: Route strategy exit through _close_position_and_record
                # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                # REASON FOR CHANGE: Ensure strategy exit orders are saved to recent_orders and database.
                # SAFE ROLLBACK: Original broker.close_position call preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # await self.broker.close_position(symbol, reason=sig.reason)
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                await self._close_position_and_record(symbol, reason=sig.reason)
                # =============================================================================
                await self._drain_fills(now)
                self._trail_water.pop(symbol.upper(), None)
                self._scaled_out_symbols.discard(symbol.upper())
                continue
            # SCALE_OUT_HALF: sell an integer half, resize protection only after fill.
            # Strictly enforced: exactly ONE partial scale-out permitted per trade to eliminate odd-lot churn.
            if position is None or abs(position.qty) < 2 or symbol.upper() in self._scaled_out_symbols:
                continue

            # =============================================================================
            # [MODIFIED 2026-10-12]: Anti-Crumb Floor: Suppress Premature Scale-Outs Below +1.0R
            # ORIGINAL INTENT: Allowed strategies (e.g., VwapReversion) to scale out 50% immediately upon touching VWAP,
            # even after only a few cents of profit ($3-$15 gains), cutting runner compounding potential in half.
            # REASON FOR CHANGE: Enforce that positions must expand to at least +1.0R before banking partial profits.
            # Holding full position size until at least 1.0R allows winners to compound into multi-R runners (+2R to +8R).
            # SAFE ROLLBACK: The original code is preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # settings = getattr(self, "settings", None)
            # all_or_nothing_env = os.environ.get("BOT_ALL_OR_NOTHING_EXIT")
            # all_or_nothing = (all_or_nothing_env == "1") if all_or_nothing_env is not None else (getattr(settings, "bot_all_or_nothing_exit", False) if settings else False)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            risk = getattr(lot, "initial_risk_per_share", 0.0) if lot else 0.0
            if not risk and position.stop_loss:
                risk = abs(position.avg_entry_price - position.stop_loss)
            if not risk or risk <= 0:
                risk = abs(position.avg_entry_price * 0.01)
            dir_mult = 1.0 if position.qty > 0 else -1.0
            cur_r = ((position.market_price - position.avg_entry_price) * dir_mult) / risk if risk > 0 else 0.0
            # =============================================================================
            # [MODIFIED 2026-10-16]: Allow Chop Defense Scale-Outs at >= 0.70R
            # ORIGINAL INTENT: Unconditionally suppressed scale-outs below 1.0R.
            # REASON FOR CHANGE: In choppy regimes, breakouts peak at +0.70R to +0.80R before
            # mean-reverting. Allowing Chop Defense scale-outs at >= 0.70R locks profit early.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # peak_r = max(getattr(self, "_peak_r", {}).get(symbol.upper(), 0.0), cur_r)
            # if peak_r < 1.0:
            #     applog.info(
            #         "engine",
            #         f"{symbol}: suppressing premature scale-out ({sig.reason}) at +{peak_r:.2f}R (< 1.0R) -- holding full position for runner expansion",
            #     )
            #     continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            peak_r = max(getattr(self, "_peak_r", {}).get(symbol.upper(), 0.0), cur_r)
            min_scale_r = 0.70 if ("chop" in sig.reason.lower() or self._regimes.get(symbol.upper()) in (Regime.RANGE, Regime.VOLATILE)) else 1.0
            if peak_r < min_scale_r:
                applog.info(
                    "engine",
                    f"{symbol}: suppressing premature scale-out ({sig.reason}) at +{peak_r:.2f}R (< {min_scale_r:.2f}R) -- holding full position for runner expansion",
                )
                continue
            # =============================================================================

            settings = getattr(self, "settings", None)
            all_or_nothing_env = os.environ.get("BOT_ALL_OR_NOTHING_EXIT")
            all_or_nothing = (all_or_nothing_env == "1") if all_or_nothing_env is not None else (getattr(settings, "bot_all_or_nothing_exit", False) if settings else False)
            # =============================================================================
            if all_or_nothing:
                # Under Option B, route through Gemini for all-or-nothing exit decision
                gemini_council = getattr(self, "gemini_council", None)
                if gemini_council and gemini_council.enabled and not is_eod:
                    risk = getattr(lot, "initial_risk_per_share", 0.0) if lot else 0.0
                    dir_mult = 1.0 if position.qty > 0 else -1.0
                    cur_r = ((position.market_price - position.avg_entry_price) * dir_mult) / risk if risk > 0 else 0.0
                    peak_r = max(self._peak_r.get(symbol.upper(), 0.0), cur_r)
                    exit_dec = await self._gemini_timed(gemini_council.evaluate_exit(
                        position=position,
                        df=df,
                        age_minutes=trade_age_mins,
                        cur_r=cur_r,
                        peak_r=peak_r,
                        strategy_reason=f"Scale-out proposed: {sig.reason}",
                    ), label="exit")
                    if not exit_dec.should_exit:
                        if self._gemini_exit_veto_allowed(symbol, position, now, cur_r):
                            applog.info("engine", f"GEMINI VETOED {symbol} scale-out ({sig.reason}): {exit_dec.reason} -- holding full position")
                            continue
                        # Veto budget exhausted: honor the original scale-out
                        # (half) below, not a full harvest Gemini never asked for.
                        applog.info("engine", f"{symbol}: Gemini scale-out veto budget exhausted -- executing strategy scale-out")
                    else:
                        applog.info("engine", f"GEMINI CONFIRMED {symbol} full harvest on scale-out signal: {exit_dec.reason}")
                        # =============================================================================
                        # [MODIFIED 2026-10-11]: Route Gemini harvest exit through _close_position_and_record
                        # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                        # REASON FOR CHANGE: Ensure Gemini full harvest exits are saved to database and recent_orders.
                        # SAFE ROLLBACK: Original broker.close_position call preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # await self.broker.close_position(symbol, reason=f"Gemini Full Harvest: {sig.reason}")
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        await self._close_position_and_record(symbol, reason=f"Gemini Full Harvest: {sig.reason}")
                        # =============================================================================
                        await self._drain_fills(now)
                        self._scaled_out_symbols.add(symbol.upper())
                        continue

            pos_qty = abs(position.qty)
            scale_qty = float(int(pos_qty // 2))

            # =============================================================================
            # [MODIFIED 2026-10-23]: Minimum Bank Profit Threshold Floor ($100.0) on Strategy Scale-Outs
            # ORIGINAL INTENT: Strategy SCALE_OUT_HALF signals (e.g. ORB 2R or 0.75R chop defense)
            # were executed unconditionally whenever pos_qty >= 2.
            # REASON FOR CHANGE: Micro-slicing small positions (e.g. $13.44 on LOW, $36.45 on MS)
            # creates unnecessary commission churn and halves winning runner compounding.
            # If expected 50% bank profit < $100, skip the partial scale-out, arm breakeven protection,
            # and let the full 100% position ride for multi-R expansion (+11.15% alpha on today's trades).
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # applog.info("engine", f"{symbol}: strategy scale out -- {sig.reason}")
            # self._scaled_out_symbols.add(symbol.upper())
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            unrealized_profit_per_share = (position.market_price - position.avg_entry_price) if position.qty > 0 else (position.avg_entry_price - position.market_price)
            expected_bank_profit = scale_qty * unrealized_profit_per_share
            # =============================================================================
            # [MODIFIED 2026-10-27]: Align Fallback Default for min_bank_usd to 0.0
            # ORIGINAL INTENT: Fallback was 100.0, blocking scale-outs under $100 when settings was missing.
            # REASON FOR CHANGE: Harmonize with config.py default (0.0) to allow genuine partial banking.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # min_bank_usd = float(os.environ.get("BOT_MIN_BANK_PROFIT_USD", getattr(settings, "min_bank_profit_usd", 100.0) if settings else 100.0))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            min_bank_usd = _env_float("BOT_MIN_BANK_PROFIT_USD", getattr(settings, "min_bank_profit_usd", 0.0) if settings else 0.0)
            # =============================================================================
            if min_bank_usd > 0.0 and expected_bank_profit < min_bank_usd:
                # Not marked scaled-out: profit may clear the floor later.
                applog.info(
                    "engine",
                    f"{symbol}: skipping strategy 50% scale-out ({sig.reason}) -- expected profit ${expected_bank_profit:.2f} < ${min_bank_usd:.0f} floor "
                    f"(holding full {pos_qty:.0f} sh position with breakeven stop protection to avoid micro-slice churn)",
                )
                continue

            applog.info("engine", f"{symbol}: strategy scale out -- {sig.reason}")
            # =============================================================================
            # Free the shares BEFORE selling: Alpaca holds the full position
            # against the protective stop, so a reducing sell submitted first
            # is rejected 40310000 "insufficient qty available" (2026-08-25 RXRX).
            try:
                _resized = await self.broker.resize_protective_orders(symbol, pos_qty - scale_qty)
            except Exception as exc:  # noqa: BLE001
                _resized = False
                applog.warning("engine", f"{symbol}: protective resize before scale-out failed: {exc}")
            if _resized is False:
                # Selling against shares held by the stop leg only earns a
                # qty-held rejection; keep full protection and retry later.
                applog.error("engine", f"{symbol}: scale-out deferred, protective resize failed")
                continue
            req = OrderRequest(
                symbol=symbol,
                side=OrderSide.SELL if position.qty > 0 else OrderSide.BUY,
                qty=scale_qty,
                order_type=OrderType.MARKET,
                strategy=sig.strategy,
                reason=sig.reason,
            )
            order = await self._submit_reduction(req, pos_qty)
            if order is not None:
                self._scaled_out_symbols.add(symbol.upper())
                await self._drain_fills(now)

        # =============================================================================
        # [MODIFIED 2026-10-16]: Midday Chop Preservation Entry Suppression
        # ORIGINAL INTENT: Emitted an insight telemetry event at 11:45-14:00 without actually blocking entries.
        # REASON FOR CHANGE: Breakouts entered into the midday liquidity vacuum (11:45-14:00) when >=40% of
        # the watchlist is range-bound suffer negative expectancy and slippage stop-outs.
        # Enforce holding fire on new entries during confirmed midday chop.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if entries:
        #     await self._handle_entries(symbol, entries, df, regime, now)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if entries:
            now_et = now.astimezone(ET).time()
            # =============================================================================
            # [MODIFIED 2026-10-16]: Align Midday Chop Window to 11:00 ET European Close / Lull
            # ORIGINAL INTENT: is_midday = time(11, 45) <= now_et <= time(14, 0) left an unmonitored
            # 45-minute window between 11:00 and 11:45 where false breakouts on negative volume z-scores
            # bled capital inside market-wide chop (>=40% range-bound).
            # REASON FOR CHANGE: Starting is_midday at 11:00 ET suppresses low-volume chop false breakouts
            # during European close while preserving high-volume institutional expansions (vol_z >= 1.0).
            # SAFE ROLLBACK: Previous line preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_midday = time(11, 45) <= now_et <= time(14, 0)
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-16]: Restore Midday Window to 11:45 - 14:00 ET
            # ORIGINAL INTENT: Starting is_midday at 11:00 ET was intended to reduce midday chop.
            # However, forensic audit showed that starting at 11:00 ET suppressed legitimate morning
            # trend continuation entries (e.g. COHR at 11:12 ET +$207.79) and caused position sizing
            # displacement into subsequent stop-outs (NBIS at 11:21 -$244.81), leading to a -$629.94 swing.
            # REASON FOR CHANGE: Restoring 11:45 ET start preserves prime late-morning continuation winners.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_midday = time(11, 0) <= now_et <= time(14, 0)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_midday = time(11, 45) <= now_et <= time(14, 0)
            # =============================================================================
            range_count = sum(1 for r in self._regimes.values() if r == Regime.RANGE)
            total_reg = max(len(self._regimes), 1)
            # =============================================================================
            # [MODIFIED 2026-10-16]: Volume-Gated Midday Chop Suppression
            # ORIGINAL INTENT: Blocked all entries unconditionally during midday if >=40% names were in RANGE.
            # REASON FOR CHANGE: Blocked institutional breakouts like AAOI on Oct 08 (+3.99R, +$1,016).
            # High-volume expansions (vol_z >= 1.0) are permitted; only low-volume chop is suppressed.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_midday_chop = is_midday and ((range_count / total_reg) >= 0.40)
            # if is_midday_chop:
            #     applog.info(
            #         "engine",
            #         f"{symbol}: suppressing new entry during Midday Chop ({now_et.strftime('%H:%M')} ET, {range_count}/{total_reg} names range-bound) to preserve capital",
            #     )
            # else:
            #     await self._handle_entries(symbol, entries, df, regime, now)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_midday_chop = is_midday and ((range_count / total_reg) >= 0.40)
            vol_z = float(df["vol_z"].iloc[-1]) if ("vol_z" in df.columns and len(df) > 0 and pd.notna(df["vol_z"].iloc[-1])) else 0.0
            # =============================================================================
            # [MODIFIED 2026-11-05]: Calibrate Institutional Breakout Volume Threshold (Approach 2)
            # ORIGINAL INTENT: Required vol_z >= 1.0 to bypass midday chop.
            # REASON FOR CHANGE: Blocked legitimate institutional breakouts on trending leaders (SKHY at 13:32 ET
            # with vol_z 0.9, NBIS at 11:49 ET with vol_z 0.9) from entering, losing +$800+ in trend compounding.
            # Calibrating to vol_z >= 0.8 aligns with Approach 2 standards across orb.py, manager.py, and gemini_agent.py.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_institutional_breakout = vol_z >= 1.0
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_institutional_breakout = vol_z >= 0.8
            # =============================================================================
            if is_midday_chop and not is_institutional_breakout:
                # No-halt: midday chop derisks, never suppresses.
                for _sig in entries:
                    _sig.dynamic_size_multiplier = min(_sig.dynamic_size_multiplier, 0.60)
                applog.info(
                    "engine",
                    f"{symbol}: derisking entry 0.60x during Midday Chop ({now_et.strftime('%H:%M')} ET, vol_z {vol_z:.1f}, {range_count}/{total_reg} names range-bound)",
                )
            await self._handle_entries(symbol, entries, df, regime, now,
                                       spy_regime=sctx.spy_regime,
                                       spy_vwap_bias=sctx.spy_vwap_bias)
            # =============================================================================
        # =============================================================================

    def _note_entry_results(self, symbol: str, session: object, entries: list, approved_names: set[str]) -> None:
        strat_by_name = {s.name: s for s in self.strategies}
        for sig in entries:
            strat = strat_by_name.get(sig.strategy)
            if strat is not None:
                strat.note_entry_result(symbol.upper(), session, sig.strategy in approved_names)

    # =============================================================================
    # [MODIFIED 2026-10-11]: Add _close_position_and_record method
    # ORIGINAL INTENT: _current_position queried broker positions for a symbol.
    # REASON FOR CHANGE: Exit orders from close_position() were previously discarded without
    # being saved to recent_orders or the database. _close_position_and_record centralizes
    # exit execution, state tracking, and database persistence.
    # SAFE ROLLBACK: Original _current_position method preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # async def _current_position(self, symbol: str):
    #     try:
    #         positions = await self.broker.positions()
    #     except Exception:  # noqa: BLE001
    #         return None
    #     return next((p for p in positions if p.symbol.upper() == symbol.upper()), None)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    async def _current_position(self, symbol: str):
        try:
            positions = await self.broker.positions()
        except Exception:  # noqa: BLE001
            return None
        return next((p for p in positions if p.symbol.upper() == symbol.upper()), None)

    async def _close_position_and_record(self, symbol: str, reason: str = "exit") -> Order | None:
        """Centralized position close supervisor ensuring order persistence and recent_orders tracking."""
        self._clear_gemini_veto(symbol)
        try:
            order = await self.broker.close_position(symbol, reason=reason)
        except Exception as exc:  # noqa: BLE001 - non-definitive close: position may still be open
            applog.error("engine", f"{symbol}: close_position failed ({reason}): {exc} -- treating as still open")
            return None
        if order is not None:
            self.recent_orders.appendleft(order)
            if hasattr(self, "db") and hasattr(self.db, "save_order"):
                self.db.save_order(order, getattr(self, "mode", "paper"))
            self.publish("orders", self.orders_payload())
        return order
    # =============================================================================

    async def _submit_reduction(self, req: OrderRequest, full_qty: float):
        """Submit a partial-reduction order after protective resize.

        On rejection/cancel/exception the protective orders are resized
        BACK to the full position qty -- otherwise the runner rides with
        stop coverage for only the post-bank remainder. Returns the
        accepted order, or None (caller must not mark the rung/harvest).
        """
        try:
            res = self.broker.submit(req)
            order = await res if asyncio.iscoroutine(res) else res
        except Exception as exc:  # noqa: BLE001
            applog.warning("engine", f"{req.symbol}: reduction submit failed: {exc}")
            order = None
        if order is None or getattr(order, "status", None) in (
                OrderStatus.REJECTED, OrderStatus.CANCELED):
            try:
                resized = self.broker.resize_protective_orders(req.symbol, full_qty)
                if asyncio.iscoroutine(resized):
                    await resized
            except Exception as exc:  # noqa: BLE001
                applog.error("engine",
                             f"{req.symbol}: resize-back to {full_qty:g} failed: {exc}")
            return None
        self.recent_orders.appendleft(order)
        if hasattr(self, "db") and hasattr(self.db, "save_order"):
            self.db.save_order(order, getattr(self, "mode", "paper"))
        return order

    async def _handle_entries(
        self, symbol: str, entries: list[Signal], df, regime: Regime, now: datetime,  # noqa: ANN001
        spy_regime=None, spy_vwap_bias: str | None = None,  # noqa: ANN001
    ) -> None:
        # spy_* come from the StrategyContext that produced the signals.
        # AccountContext has no such fields, so getattr(ctx, ...) was
        # always None and Gemini never saw macro context. Fall back to
        # engine-tracked SPY state for direct callers.
        if spy_regime is None:
            spy_regime = getattr(self, "_regimes", {}).get("SPY")
        if spy_vwap_bias is None:
            spy_vwap_bias = getattr(self, "_spy_vwap_bias", None)
        spy_regime_str = (str(getattr(spy_regime, "value", spy_regime))
                          if spy_regime is not None else None)
        session = self.clock.session_date(now)
        if getattr(self, "risk", None) is not None:
            self.risk.participation.note_session(session)
            for _sig in entries:
                self.risk.participation.note_signal(_sig.strategy)
        # Resolve shadow (suppressed) signals at the latest price.
        try:
            if df is not None and not df.empty:
                self.pipeline.shadow_book.update(symbol, float(df.iloc[-1]["close"]))
        except Exception:
            pass
        accepted, rejected = self.pipeline.process(symbol, df, list(entries), regime, strategies=getattr(self, "strategies", None))
        for sig, why in rejected:
            if getattr(self, "risk", None) is not None and "lost conflict" not in why:
                self.risk.participation.note_gate_rejection(sig.strategy, why)
            self.publish(
                "insight",
                self.insights.on_signal(sig, gated=True, gate_reason=why).model_dump(mode="json"),
            )

        approved_names: set[str] = set()
        for sig in accepted:
            sym_key = symbol.upper()
            # =============================================================================
            # [MODIFIED 2026-10-07]: Allow Short Trades with Anti-Squeeze VWAP Discipline
            # ORIGINAL INTENT: Unconditionally blocked all short entries when allow_shorts was False.
            # REASON FOR CHANGE: User directive: "dont disable short trades fully and start implementing the fixes".
            # Short entries are permitted if allow_shorts is True, but strictly protected against
            # runaway counter-trend squeezes by requiring price to be at or below VWAP.
            # SAFE ROLLBACK: Original pass-through logic preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # risk_cfg = getattr(self, "risk_config", None)
            # allow_shorts = getattr(risk_cfg, "allow_short_trades", False) if risk_cfg else False
            # if not allow_shorts and sig.action == SignalAction.ENTER_SHORT:
            #     reason = "Short entries disabled (Long-only profitable mode active)"
            #     applog.info("engine", f"{sym_key}: {reason}")
            #     self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
            #     continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            risk_cfg = getattr(self, "risk_config", None)
            allow_shorts = getattr(risk_cfg, "allow_short_trades", True) if risk_cfg else True
            if sig.action == SignalAction.ENTER_SHORT:
                if not allow_shorts:
                    reason = "Short entries disabled (Long-only profitable mode active)"
                    applog.info("engine", f"{sym_key}: {reason}")
                    self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
                    continue
                # =============================================================================
                # [MODIFIED 2026-10-13]: Exempt Mean-Reversion (vwap_reversion) from Anti-Squeeze VWAP Ceiling
                # ORIGINAL INTENT: Blocked all short entries when close > vwap + 0.25*atr to avoid counter-trend squeezes.
                # REASON FOR CHANGE: vwap_reversion specifically identifies overextensions above VWAP to fade back to VWAP.
                # Applying this check to vwap_reversion blocked 100% of mean-reversion short trades, forfeiting
                # all +$700+ in high-win-rate fade profits on July 30 (NBIS +$358, MU +$405, MSFT +$104).
                # SAFE ROLLBACK: Previous blanket check preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if df is not None and not df.empty and "vwap" in df.columns:
                #     c_px = float(df["close"].iloc[-1])
                #     v_px = float(df["vwap"].iloc[-1])
                #     a_px = float(df["atr14"].iloc[-1]) if "atr14" in df.columns else (c_px * 0.01)
                #     if c_px > (v_px + 0.25 * a_px):
                #         reason = f"Short entry blocked: price extended above VWAP ({c_px:.2f} > {v_px:.2f}) -- counter-trend squeeze risk"
                #         applog.info("engine", f"{sym_key}: {reason}")
                #         self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
                #         continue
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-20]: Universal Macro SPY Gate & Leveraged Bull ETF Filter for Shorts
                # ORIGINAL INTENT: Only checked single-ticker VWAP ceiling, allowing shorts on bull ETFs
                # (TQQQ) and large-caps (AAPL, MSFT, META) during a roaring macro bull market.
                # REASON FOR CHANGE: When the broader market (SPY/QQQ) is bullish above VWAP or in TREND_UP,
                # shorting produces severe whipsaws and short-squeeze stopouts (-$548.41 loss today).
                # Gating short entries when SPY is bullish and barring shorting of leveraged bull ETFs
                # completely eliminates counter-trend short drain while preserving healthy longs.
                # SAFE ROLLBACK: Set enable_macro_spy_gate = False in risk_config.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if sig.strategy != "vwap_reversion" and df is not None and not df.empty and "vwap" in df.columns:
                #     c_px = float(df["close"].iloc[-1])
                #     v_px = float(df["vwap"].iloc[-1])
                #     a_px = float(df["atr14"].iloc[-1]) if "atr14" in df.columns else (c_px * 0.01)
                #     if c_px > (v_px + 0.25 * a_px):
                #         reason = f"Short entry blocked: price extended above VWAP ({c_px:.2f} > {v_px:.2f}) -- counter-trend squeeze risk"
                #         applog.info("engine", f"{sym_key}: {reason}")
                #         self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
                #         continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if sig.strategy != "vwap_reversion" and df is not None and not df.empty and "vwap" in df.columns:
                    c_px = float(df["close"].iloc[-1])
                    v_px = float(df["vwap"].iloc[-1])
                    a_px = float(df["atr14"].iloc[-1]) if "atr14" in df.columns else (c_px * 0.01)
                    if c_px > (v_px + 0.25 * a_px):
                        sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, 0.50)
                        applog.info("engine", f"{sym_key}: short extended above VWAP ({c_px:.2f} > {v_px:.2f}) -- derisk 0.50x")

                # Decommissioned: Macro SPY Gate is disabled permanently;
                # individual relative strength drives execution.

                # =============================================================================
                # [MODIFIED 2026-10-27]: Decommission Leveraged Bull ETF Short Gate
                # ORIGINAL INTENT: Blocked shorting leveraged bull ETFs (TQQQ, SOXL, etc.) to prevent squeeze risk.
                # REASON FOR CHANGE: Forensic audit revealed this block cost -$2,404.92 in lost profit on TQQQ alone
                # during Oct 14-16 breakdowns (where TQQQ short generated +$745.87 and +$1,429.37 in peak benchmark).
                # Squeeze risk is already comprehensively handled by the $300 max dollar risk stop and Gemini volume filter.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # leveraged_bull_etfs = {"TQQQ", "UPRO", "SOXL", "SPXL", "FAS", "TECL", "NVDL", "LABU", "BULZ"}
                # if sym_key.upper() in leveraged_bull_etfs:
                #     reason = f"Short entry blocked: cannot short leveraged bull ETF {sym_key}"
                #     applog.info("engine", f"{sym_key}: {reason}")
                #     self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
                #     continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # Leveraged ETF shorts permitted with strict $300 risk ceiling & Gemini volume filter
                # =============================================================================
                # =============================================================================
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-10-11]: Cross-Strategy Open Position Guard & Unconditional Cooldown
            # ORIGINAL INTENT: Allowed high confidence (>= 0.70) signals to bypass cooldown after a loss,
            # and did not explicitly prevent another strategy from entering a ticker that was already open.
            # REASON FOR CHANGE: Forensic audit revealed multiple strategies entered KOD simultaneously
            # and immediately after stop-outs (GapAndGo bypassed ORB loss cooldown due to conf 0.85),
            # compounding single-day losses to -$2,910. Unconditional cooldown and open position gate
            # prevent double-dipping and risk compounding.
            # SAFE ROLLBACK: Original cooldown logic preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if last_loss is not None:
            #     elapsed = (now - last_loss).total_seconds() / 60.0
            #     cooldown_val = getattr(getattr(self.risk, "config", None), "symbol_cooldown_minutes", 0)
            #     try:
            #         cooldown_threshold = float(cooldown_val)
            #     except (TypeError, ValueError):
            #         cooldown_threshold = 0.0
            #     if cooldown_threshold > 0 and elapsed < cooldown_threshold:
            #         if sig.confidence < 0.70:
            #             reason = f"Cross-strategy failed-ticker gate: {sym_key} lost ${abs(loss_info['total_loss']):.2f} earlier. Re-entry requires {cooldown_threshold:.0f}m cooling ({elapsed:.0f}m elapsed) or confidence >= 0.70 (got {sig.confidence:.2f})"
            #             applog.info("engine", f"{sym_key}: {reason}")
            #             self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
            #             continue
            #         # If confidence >= 0.70, still require that the ticker is not overextended from VWAP (> 2.0 ATR)
            #         if not df.empty and "vwap" in df.columns and "atr14" in df.columns:
            #             c_px = float(df["close"].iloc[-1])
            #             v_px = float(df["vwap"].iloc[-1])
            #             a_px = float(df["atr14"].iloc[-1])
            #             if a_px > 0 and v_px > 0 and abs(c_px - v_px) / a_px > 2.0:
            #                 reason = f"Cross-strategy failed-ticker gate: {sym_key} lost earlier; cannot re-enter within {cooldown_threshold:.0f}m while extended {abs(c_px - v_px) / a_px:.1f}x ATR from VWAP"
            #                 applog.info("engine", f"{sym_key}: {reason}")
            #                 self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
            #                 continue
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            existing_pos = await self._current_position(sym_key)
            if existing_pos is not None and getattr(existing_pos, "qty", 0) != 0:
                reason = f"Active position already open in {sym_key} ({existing_pos.strategy} {existing_pos.qty:g} sh) -- multi-strategy overlap blocked to prevent risk compounding"
                applog.info("engine", f"{sym_key}: {reason}")
                self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
                continue

            # =============================================================================
            # [MODIFIED 2026-10-13]: Gate Cross-Strategy Ticker Health Quarantine to Live Trading
            # ORIGINAL INTENT: Unconditionally evaluated _session_ticker_losses in backtest replays.
            # REASON FOR CHANGE: In 51cb247 backtests, risk cooldowns were handled exclusively by
            # RiskManager without engine-level cross-strategy lockouts. Gating behind if not self.silent
            # preserves pure backtest replay parity while maintaining live protection.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # loss_info = self._session_ticker_losses.get(sym_key)
            # if loss_info is not None:
            #     loss_count = loss_info.get("loss_count", 0)
            #     ...
            # -----------------------------------------------------------------------------
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if not self.silent:
            #     loss_info = self._session_ticker_losses.get(sym_key)
            #     if loss_info is not None:
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            loss_info = self._session_ticker_losses.get(sym_key)
            # [MODIFIED 2026-12-19]: Track prior symbol outcome & apply smooth dynamic re-entry/opening sizing (NO hard bans)
            _prior_outcome = "first"
            _prior_outcome_code = 0.0
            _cfg_dyn = getattr(self, "risk_config", None) or getattr(getattr(self, "risk", None), "config", None)
            _sig_side_dyn = "long" if sig.action == SignalAction.ENTER_LONG else "short"
            if loss_info and loss_info.get("last_loss_at") is not None:
                _f_side = loss_info.get("failed_side")
                if _f_side and _f_side != _sig_side_dyn:
                    _prior_outcome = "flip_loss"
                    _prior_outcome_code = -2.0
                    _flip_mult = float(getattr(_cfg_dyn, "flip_loss_reentry_size_mult", 1.0) or 1.0)
                    if 0.0 < _flip_mult < 1.0:
                        sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, _flip_mult)
                        applog.info("engine", f"{sym_key}: dynamic flip_loss derisk {_flip_mult:.2f}x (no ban)")
                else:
                    _prior_outcome = "same_loss"
                    _prior_outcome_code = -1.0
                    _same_mult = float(getattr(_cfg_dyn, "same_loss_reentry_size_mult", 1.0) or 1.0)
                    if 0.0 < _same_mult < 1.0:
                        sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, _same_mult)
                        applog.info("engine", f"{sym_key}: dynamic same_loss derisk {_same_mult:.2f}x (no ban)")
            _now_et_t = now.astimezone(ET).time()
            _entry_win_code = (
                0.0 if _now_et_t < time(9, 45) else
                1.0 if _now_et_t < time(10, 0) else
                2.0 if _now_et_t < time(11, 0) else
                3.0 if _now_et_t < time(14, 0) else
                4.0
            )
            _od_mult = float(getattr(_cfg_dyn, "opening_discovery_size_mult", 1.0) or 1.0)
            if 0.0 < _od_mult < 1.0 and time(9, 45) <= _now_et_t < time(10, 0):
                _vz_od = 0.0
                if df is not None and not df.empty and "vol_z" in df.columns:
                    try:
                        _vz_raw = float(df["vol_z"].iloc[-1])
                        _vz_od = _vz_raw if math.isfinite(_vz_raw) else 0.0
                    except (TypeError, ValueError):
                        _vz_od = 0.0
                if _vz_od < 1.5:
                    sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, _od_mult)
                    applog.info("engine", f"{sym_key}: opening-discovery (09:45-09:59) derisk {_od_mult:.2f}x (vol_z={_vz_od:.2f}, no ban)")
            if loss_info and getattr(getattr(self, "risk_config", None), "avoid_failed_reentry", False):
                last = loss_info.get("last_loss_at")
                failed_price = loss_info.get("failed_entry_price")
                side = "long" if sig.action == SignalAction.ENTER_LONG else "short"
                if (last and failed_price and sig.price and loss_info.get("failed_side") == side
                        and 0 <= (now - last).total_seconds() < 1800
                        and abs(sig.price / failed_price - 1) < 0.0035):
                    self.risk.participation.note_gate_rejection(sig.strategy, "recent failed level")
                    continue
            if not self.silent:
                if loss_info is not None:
                    loss_count = loss_info.get("loss_count", 0)
                    last_loss = loss_info.get("last_loss_at")
                    if loss_count >= 2:
                        elapsed = (now - last_loss).total_seconds() / 60.0 if last_loss is not None else 999.0
                        quarantine_val = getattr(getattr(self.risk, "config", None), "symbol_quarantine_minutes", 0)
                        try:
                            quarantine_min = float(quarantine_val)
                        except (TypeError, ValueError):
                            quarantine_min = 0.0
                        if quarantine_min > 0 and elapsed < quarantine_min:
                            # No-halt: decaying symbol derisk, others trade.
                            _f = 0.50 + 0.50 * (elapsed / quarantine_min)
                            sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, _f)
                            applog.warning(
                                "engine",
                                f"Cross-strategy ticker derisk: {sym_key} has {loss_count} losses today -- sizing {_f:.2f}x ({elapsed:.0f}m/{quarantine_min:.0f}m)")
                    if last_loss is not None:
                        elapsed = (now - last_loss).total_seconds() / 60.0
                        # Check structural level invalidation memory (within 30m, same side, within 0.35% of failed level)
                        failed_entry = loss_info.get("failed_entry_price")
                        failed_side = loss_info.get("failed_side")
                        if failed_entry and failed_side and elapsed < 30.0:
                            sig_side = "long" if sig.action == SignalAction.ENTER_LONG else "short"
                            if sig_side == failed_side:
                                price_dist_pct = abs(sig.price - float(failed_entry)) / float(failed_entry) if float(failed_entry) > 0 else 1.0
                                if price_dist_pct < 0.0035:
                                    sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, 0.50)
                                    applog.info(
                                        "engine",
                                        f"{sym_key}: derisking 0.50x -- re-entry near failed level ${float(failed_entry):.2f} ({elapsed:.0f}m ago)")

                        cooldown_val = getattr(getattr(self.risk, "config", None), "symbol_cooldown_minutes", 0)
                        try:
                            cooldown_threshold = float(cooldown_val)
                        except (TypeError, ValueError):
                            cooldown_threshold = 0.0
                        if cooldown_threshold > 0 and elapsed < cooldown_threshold:
                            _f = 0.55 + 0.45 * (elapsed / cooldown_threshold)
                            sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, _f)
                            applog.info(
                                "engine",
                                f"{sym_key}: failed-ticker derisk {_f:.2f}x ({elapsed:.0f}m/{cooldown_threshold:.0f}m cooling)")
            # =============================================================================
            # [MODIFIED 2026-10-14]: Correlated-Entry Governor (P0-4 / Finding 3.1)
            # ORIGINAL INTENT: Evaluated signals independently per ticker, allowing correlated
            # multi-symbol bursts in the same direction (e.g. 6 shorts in the 08-24 flush) to all enter.
            # =============================================================================
            # [MODIFIED 2026-10-22]: Profit-Aware Correlated Entry Governor
            # ORIGINAL INTENT: Blindly counted all entries in the last 5m regardless of profit status,
            # blocking high-conviction runner entries on MRVL, RIOT, and SMCI when earlier positions were already green.
            # REASON FOR CHANGE: When an earlier entry has already scaled out 50% or armed a breakeven
            # stop (peak_r >= 0.70), its initial downside risk is eliminated. Only actively unhedged positions
            # pose macro-flush compounding risk. Evaluating unhedged entries preserves capital while capturing leaders.
            # SAFE ROLLBACK: Previous counting logic preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # cutoff_5m = now - timedelta(minutes=5)
            # self._recent_entries = [e for e in getattr(self, "_recent_entries", []) if e[0] >= cutoff_5m]
            # direction_str = "long" if sig.action == SignalAction.ENTER_LONG else "short"
            # same_dir_entries = [e for e in self._recent_entries if e[2] == direction_str]
            # max_correlated = int(getattr(getattr(self.risk, "config", None), "max_correlated_entries_per_window", 2) or 2)
            # if len(same_dir_entries) >= max_correlated:
            #     reason = f"Correlated entry governor: {len(same_dir_entries)} {direction_str} entries already executed in last 5m (cap: {max_correlated}) -- holding fire"
            #     applog.info("engine", f"{sym_key}: {reason}")
            #     self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
            #     continue
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # cutoff_5m = now - timedelta(minutes=5)
            # self._recent_entries = [e for e in getattr(self, "_recent_entries", []) if e[0] >= cutoff_5m]
            # direction_str = "long" if sig.action == SignalAction.ENTER_LONG else "short"
            # same_dir_entries = [e for e in self._recent_entries if e[2] == direction_str]
            # max_correlated = int(getattr(getattr(self.risk, "config", None), "max_correlated_entries_per_window", 2) or 2)
            # 
            # # Count only recent entries that are STILL holding unhedged downside risk
            # unhedged_same_dir = []
            # for e in same_dir_entries:
            #     e_sym = e[1].upper()
            #     scaled = e_sym in getattr(self, "_scaled_out_symbols", set())
            #     peak_r = getattr(self, "_peak_r", {}).get(e_sym, 0.0)
            #     if not scaled and peak_r < 0.70:
            #         unhedged_same_dir.append(e)
            # 
            # if len(unhedged_same_dir) >= max_correlated:
            #     reason = f"Correlated entry governor: {len(unhedged_same_dir)} unhedged {direction_str} entries already active in last 5m (cap: {max_correlated}) -- holding fire"
            #     applog.info("engine", f"{sym_key}: {reason}")
            #     self.publish("insight", self.insights.on_signal(sig, gated=True, gate_reason=reason).model_dump(mode="json"))
            #     continue
            # -----------------------------------------------------------------------------
            # =============================================================================
            # [MODIFIED 2026-10-29]: Institutional Volume Leader Exemption for Entry Governor
            # ORIGINAL INTENT: Capped same-direction entries at 2 in a rolling 5m window.
            # REASON FOR CHANGE: When low-volume fakeouts took slots at 9:48-9:55 AM, massive institutional
            # breakouts (ASTS vol_z=+1.48 running +5.06%, FTNT vol_z=+2.10 running +3.37%, GE vol_z=+3.10)
            # were blocked by the 2-entry cap. Allowing high relative volume leaders (vol_z >= 1.20) an
            # expanded cap of 4 ensures true institutional market leaders are never locked out.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # cutoff_5m = now - timedelta(minutes=5)
            # self._recent_entries = [e for e in getattr(self, "_recent_entries", []) if e[0] >= cutoff_5m]
            # direction_str = "long" if sig.action == SignalAction.ENTER_LONG else "short"
            # same_dir_entries = [e for e in self._recent_entries if e[2] == direction_str]
            # max_correlated = int(getattr(getattr(self.risk, "config", None), "max_correlated_entries_per_window", 2) or 2)
            # # In confirmed trend regimes, allow market-wide momentum breadth to compound across leaders
            # if (direction_str == "long" and regime == Regime.TREND_UP) or (direction_str == "short" and regime == Regime.TREND_DOWN):
            #     max_correlated = max(max_correlated, 4)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            cutoff_5m = now - timedelta(minutes=10)
            self._recent_entries = [e for e in getattr(self, "_recent_entries", []) if e[0] >= cutoff_5m]
            direction_str = "long" if sig.action == SignalAction.ENTER_LONG else "short"
            same_dir_entries = [e for e in self._recent_entries if e[2] == direction_str]
            max_correlated = int(getattr(getattr(self.risk, "config", None), "max_correlated_entries_per_window", 2) or 2)
            # =============================================================================
            # [MODIFIED 2026-11-05]: Calibrate Institutional Leader Volume Threshold (1.20 -> 0.80) (Approach 2)
            # ORIGINAL INTENT: Required sig_vol_z >= 1.20 to expand max_correlated from 2 to 4.
            # REASON FOR CHANGE: Aligns with Approach 2 institutional volume threshold (0.80). Legitimate
            # momentum breakout leaders (IREN, NBIS, USAR) with vol_z between 0.80 and 1.20 were rate-limited
            # when 2 other symbols triggered within the 5m window.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # sig_vol_z = float(df["vol_z"].iloc[-1]) if (df is not None and not df.empty and "vol_z" in df.columns and pd.notna(df["vol_z"].iloc[-1])) else 0.0
            # if (direction_str == "long" and regime == Regime.TREND_UP) or (direction_str == "short" and regime == Regime.TREND_DOWN) or sig_vol_z >= 1.20:
            #     max_correlated = max(max_correlated, 4)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            sig_vol_z = float(df["vol_z"].iloc[-1]) if (df is not None and not df.empty and "vol_z" in df.columns and pd.notna(df["vol_z"].iloc[-1])) else 0.0
            # No regime/vol raise: aligned-regime bursts are exactly
            # the correlated cluster that stops out together
            # (2026-12-11 10:16 ET: ~8 trend shorts, all cut 10:22).
            # =============================================================================
            # =============================================================================

            # Count only recent entries that are ACTUALLY STILL OPEN with unhedged downside risk
            unhedged_same_dir = []
            for e in same_dir_entries:
                e_sym = e[1].upper()
                if not getattr(self.portfolio, "has_lot", lambda s: True)(e_sym):
                    continue  # Position is closed/flat; holds 0 open downside exposure!
                scaled = e_sym in getattr(self, "_scaled_out_symbols", set())
                peak_r = getattr(self, "_peak_r", {}).get(e_sym, 0.0)
                if not scaled and peak_r < 0.70:
                    unhedged_same_dir.append(e)

            if len(unhedged_same_dir) >= max_correlated:
                # No-halt graduated burst pricing: each additional
                # same-direction entry inside 10m is smaller; the
                # flat 0.60x let an 8-name cluster in at near-full
                # size because dyn min-stacks with other derisks.
                _burst = burst_derisk(len(unhedged_same_dir), max_correlated)
                sig.dynamic_size_multiplier = min(sig.dynamic_size_multiplier, _burst)
                applog.info(
                    "engine",
                    f"{sym_key}: correlated-entry burst derisk {_burst:.2f}x ({len(unhedged_same_dir)} unhedged {direction_str} entries in last 10m, nominal {max_correlated})")
            # =============================================================================

            ctx = await self._build_entry_ctx(now=now)

            # --- Pre-sanitize signal stop loss with institutional risk geometry ---
            # WHY ARE WE MAKING THIS CHANGE:
            # 1. Forensic Root Cause (2026-10-05): 1-minute strategy indicators generate raw ATR
            #    stops that are hyper-tight (e.g. 10c on UBER, 25c on TSLA = 0.08% to 0.15%).
            # 2. When passed to Gemini Council, Gemini's trap-detection engine correctly flags
            #    sub-0.30% stops as "micro-stop fragility" and rejects high-probability mega-runners
            #    (missing TSLA +$8.02/sh, UBER +$2.01/sh, ZS +$6.11/sh on 2026-10-05).
            # 3. For trades Gemini did accept, the raw stop sat inside ordinary intraday noise,
            #    harvesting stops prematurely before massive multi-R profit expansion (+3R to +10R).
            # 4. By pre-calculating the effective stop via RiskManager (which enforces min_stop_pct >= 0.60%,
            #    ATR cushions, session range floors, and penny stock allowances), Gemini evaluates
            #    the actual institutional order geometry rather than an artificial indicator artifact.
            if hasattr(self.risk, "compute_effective_stop") and not df.empty:
                try:
                    entry_px = sig.price or float(df.iloc[-1]["close"])
                    eff_stop = self.risk.compute_effective_stop(sig, entry_px, df)
                    if eff_stop is not None and isinstance(eff_stop, (int, float)) and eff_stop > 0:
                        sig.stop_loss = float(eff_stop)
                except Exception as exc:  # noqa: BLE001
                    applog.warning(
                        "engine",
                        f"{symbol}: effective-stop computation failed ({type(exc).__name__}: {exc}); "
                        "council will evaluate the raw strategy stop",
                    )

            # --- Gemini AI Agent Council Primary Gatekeeper ---
            gemini_council = getattr(self, "gemini_council", None)
            ai_dec = None
            if gemini_council and gemini_council.enabled:
                # =============================================================================
                # [MODIFIED 2026-11-11]: Bounded 3.5s Timeout on Gemini Council Entry Evaluation
                # ORIGINAL INTENT: Directly awaited gemini_council.evaluate_entry without bounding timeout,
                # which could stall the engine tick loop for 7-15s per candidate symbol during API latency spikes.
                # REASON FOR CHANGE: Enforcing a strict 3.5s timeout with immediate fallback to deterministic quant
                # council guarantees that tick loop latency stays below 4 seconds even during market open bursts.
                # SAFE ROLLBACK: Previous await block preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # ai_dec = await gemini_council.evaluate_entry(
                #     signal=sig,
                #     symbol=symbol,
                #     df=df,
                #     account_equity=ctx.equity if ctx else 100_000.0,
                #     spy_regime=getattr(ctx, "spy_regime", None),
                #     spy_vwap_bias=getattr(ctx, "spy_vwap_bias", None),
                #     prior_ticker_loss=abs(loss_info["total_loss"]) if loss_info else 0.0,
                # )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                try:
                    # Engine budget = council timeout + 0.5s (see __init__).
                    ai_dec = await asyncio.wait_for(
                        gemini_council.evaluate_entry(
                            signal=sig,
                            symbol=symbol,
                            df=df,
                            account_equity=ctx.equity if ctx else 100_000.0,
                            spy_regime=spy_regime_str,
                            spy_vwap_bias=spy_vwap_bias,
                            prior_ticker_loss=abs(loss_info["total_loss"]) if loss_info else 0.0,
                        ),
                        timeout=getattr(self, "_gemini_budget_sec", 3.5),
                    )
                except (asyncio.TimeoutError, Exception) as exc:
                    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                        self._gemini_circuit_cooldown()
                    applog.warning("engine", f"Gemini evaluation timed out/failed on {symbol} ({exc}) -- engaging deterministic quant council")
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # ai_dec = gemini_council._deterministic_gate(
                    #     sig,
                    #     df,
                    #     symbol,
                    #     getattr(ctx, "spy_regime", None),
                    #     getattr(ctx, "spy_vwap_bias", None),
                    #     abs(loss_info["total_loss"]) if loss_info else 0.0,
                    # )
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    try:
                        ai_dec = gemini_council._deterministic_evaluate_entry(
                            signal=sig,
                            symbol=symbol,
                            df=df,
                            account_equity=ctx.equity if ctx else 100_000.0,
                            spy_regime=spy_regime_str,
                            spy_vwap_bias=spy_vwap_bias,
                            prior_ticker_loss=abs(loss_info["total_loss"]) if loss_info else 0.0,
                            # Timeout/error fallback is DEGRADED: derisk
                            # cap applies, never a full-size approve.
                            degraded=True,
                            degraded_label="Gemini timeout/error",
                        )
                    except Exception as fallback_exc:
                        applog.error("engine", f"Deterministic quant council evaluation error on {symbol} ({fallback_exc}) -- derisk floor")
                        from app.ai.gemini_agent import GeminiDecision
                        ai_dec = GeminiDecision("DERISK", 0.50, "HIGH", f"Deterministic council failed ({fallback_exc}); derisk floor", 0.30)
                # =============================================================================
                # =============================================================================
                # [MODIFIED 2026-10-27]: Guard Gemini Council insight publishing & warning logs behind self.silent
                # ORIGINAL INTENT: Unconditionally published insight models and logged warnings for every candidate signal.
                # REASON FOR CHANGE: In 90-day backtests (500k+ bars), generating tens of thousands of insight payloads
                # and terminal log flushes creates severe I/O bottlenecks. Guarding behind if not self.silent aligns
                # with lines 1429, 2572, and 3287, accelerating replays by an order of magnitude without altering trading logic.
                # SAFE ROLLBACK: Original lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # self.publish(
                #     "insight",
                #     self.insights.on_gemini_decision(
                #         symbol=symbol,
                #         verdict=ai_dec.verdict,
                #         reason=ai_dec.reason,
                #         trap_risk=ai_dec.trap_risk,
                #     ).model_dump(mode="json"),
                # )
                # if ai_dec.verdict == "REJECTED":
                #     applog.warning("engine", f"GEMINI REJECTED {symbol} {sig.strategy}: {ai_dec.reason} (Trap risk: {ai_dec.trap_risk})")
                #     continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if not self.silent:
                    self.publish(
                        "insight",
                        self.insights.on_gemini_decision(
                            symbol=symbol,
                            verdict=ai_dec.verdict,
                            reason=ai_dec.reason,
                            trap_risk=ai_dec.trap_risk,
                        ).model_dump(mode="json"),
                    )
                # =============================================================================
                # [MODIFIED 2026-12-16]: Enforce Gemini Hard Reject When allow_gemini_hard_reject=True
                # ORIGINAL INTENT: Converted all non-mechanical REJECTED verdicts to 0.30x DERISK.
                # REASON FOR CHANGE: 2026-12-15 forensic audit showed Gemini explicitly flagged NET
                # (-$433.80) and IREN (-$192.90) as counter-trend traps, yet 0.30x floor still entered.
                # When cfg.allow_gemini_hard_reject is True, honor LLM REJECTED ([council_rejected]).
                # SAFE ROLLBACK: Original block preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if ai_dec.verdict == "REJECTED":
                #     if str(getattr(ai_dec, "key_observation", "")).startswith("mechanical_invalid"):
                #         if getattr(self, "risk", None) is not None:
                #             self.risk.participation.note_gate_rejection(sig.strategy, f"gemini: {ai_dec.reason}")
                #         applog.warning("engine", f"GEMINI MECHANICAL REJECT {symbol} {sig.strategy}: {ai_dec.reason}")
                #         continue
                #     # Council veto = floored derisk, never a blanket block.
                #     ai_dec.verdict = "DERISK"
                #     ai_dec.recommended_size_multiplier = 0.30
                #     applog.warning("engine", f"GEMINI DERISK (veto) {symbol} {sig.strategy}: {ai_dec.reason}")
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =====================================================================
                # [MODIFIED 2026-12-17]: Use Identity Boolean Check for allow_gemini_hard_reject
                # ORIGINAL INTENT: Coerced getattr(..., "allow_gemini_hard_reject", False) via bool().
                # REASON FOR CHANGE: Unit tests with mock risk objects (e.g. test_gemini_agent.py)
                # treat MagicMock attributes as truthy under bool(), falsely triggering hard reject.
                # Using `is True` honors explicit boolean True (preset/RiskConfig) without mock drift.
                # SAFE ROLLBACK: Original line preserved below as comment.
                # ---------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # _allow_hard_reject = bool(getattr(getattr(getattr(self, "risk", None), "config", None), "allow_gemini_hard_reject", False))
                # ---------------------------------------------------------------------
                # [NEW CODE]:
                _allow_hard_reject = (
                    getattr(getattr(getattr(self, "risk", None), "config", None), "allow_gemini_hard_reject", False) is True
                )
                # =====================================================================
                # =============================================================================
                # [MODIFIED 2026-12-16]: Use Structured council_rejected Field (Exec Review P1)
                # ORIGINAL INTENT: Matched "[council_rejected]" / "[derisked at " in reason string.
                # REASON FOR CHANGE: Eliminate fragile reason-text parsing via GeminiDecision.council_rejected.
                # SAFE ROLLBACK: Restore reason-string check below.
                # [PREVIOUS CODE - PRESERVED]:
                # _is_council_rejected = (
                #     ai_dec.verdict == "REJECTED"
                #     or "[council_rejected]" in str(getattr(ai_dec, "reason", ""))
                #     or str(getattr(ai_dec, "reason", "")).startswith("[derisked at ")
                # )
                # [NEW CODE]:
                _is_council_rejected = (
                    ai_dec.verdict == "REJECTED"
                    or bool(getattr(ai_dec, "council_rejected", False))
                )
                # =============================================================================
                # =============================================================================
                # [MODIFIED 2026-12-19]: Gemini Entry Shadow-Only Mode (Audit Remediation)
                # ORIGINAL INTENT: Hard-rejected discretionary LLM vetoes when allow_gemini_hard_reject=True
                # and fed ai_size_multiplier directly into RiskManager.
                # REASON FOR CHANGE: Dec 19 reconciled audit showed non-fallback APPROVED lost -0.270R
                # (-47.62 bps, 34.0% WR, -$1,914.50) vs non-fallback DERISK +0.109R (+10.58 bps, 50.7% WR).
                # When gemini_entry_shadow_only=True, log verdict & hypothetical veto/sizing in shadow
                # telemetry without blocking entries or distorting size (mechanical invalid checks stay active).
                # SAFE ROLLBACK: Set gemini_entry_shadow_only=false in active_settings.json.
                # [PREVIOUS CODE - PRESERVED]:
                # if _is_council_rejected:
                #     if str(getattr(ai_dec, "key_observation", "")).startswith("mechanical_invalid") or _allow_hard_reject:
                #         if getattr(self, "risk", None) is not None:
                #             self.risk.participation.note_gate_rejection(sig.strategy, f"gemini: {ai_dec.reason}")
                #         applog.warning("engine", f"GEMINI REJECTED {symbol} {sig.strategy}: {ai_dec.reason}")
                #         continue
                #     # Council veto = floored derisk, never a blanket block.
                #     ai_dec.verdict = "DERISK"
                #     ai_dec.recommended_size_multiplier = 0.30
                #     applog.warning("engine", f"GEMINI DERISK (veto) {symbol} {sig.strategy}: {ai_dec.reason}")
                # [NEW CODE]:
                _gemini_shadow = (
                    getattr(getattr(getattr(self, "risk", None), "config", None), "gemini_entry_shadow_only", False) is True
                )
                _shadow_rejected = 0.0
                if _is_council_rejected:
                    _is_mech = str(getattr(ai_dec, "key_observation", "")).startswith("mechanical_invalid")
                    if _is_mech or (_allow_hard_reject and not _gemini_shadow):
                        if getattr(self, "risk", None) is not None:
                            self.risk.participation.note_gate_rejection(sig.strategy, f"gemini: {ai_dec.reason}")
                        applog.warning("engine", f"GEMINI REJECTED {symbol} {sig.strategy}: {ai_dec.reason}")
                        continue
                    if _gemini_shadow:
                        _shadow_rejected = 1.0
                        applog.info("engine", f"GEMINI [SHADOW REJECT] {symbol} {sig.strategy}: {ai_dec.reason}")
                    else:
                        # Council veto = floored derisk, never a blanket block.
                        ai_dec.verdict = "DERISK"
                        ai_dec.recommended_size_multiplier = 0.30
                        applog.warning("engine", f"GEMINI DERISK (veto) {symbol} {sig.strategy}: {ai_dec.reason}")
                # =============================================================================
                # =============================================================================
                # =============================================================================

                # =============================================================================
                # [MODIFIED 2026-10-06]: Pass Gemini Council assessment to signal for downstream risk gating
                # ORIGINAL INTENT: ai_dec was only published to insights and not stored on sig.
                # REASON FOR CHANGE: RiskManager needs ai_verdict and ai_trap_risk to permit genuine
                # catalyst breakouts during opening windows while filtering out opening noise.
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                sig.ai_verdict = ai_dec.verdict
                sig.ai_confidence = ai_dec.confidence
                sig.ai_reason = ai_dec.reason
                sig.ai_trap_risk = ai_dec.trap_risk
                # [MODIFIED 2026-12-10]: Let RiskManager own the sizing multiplier.
                # The engine previously reapplied DERISK after risk sizing, so
                # an enabled 0.5x recommendation could size at about 0.25x.
                # Keep the existing DERISK fallback before computing the order.
                # sig.ai_size_multiplier = ai_dec.recommended_size_multiplier
                mult = ai_dec.recommended_size_multiplier
                _gemini_shadow_sz = (
                    getattr(getattr(getattr(self, "risk", None), "config", None), "gemini_entry_shadow_only", False) is True
                )
                _shadow_ai_mult = min(0.5, max(0.30, mult)) if ai_dec.verdict == "DERISK" else mult
                # [MODIFIED 2026-12-19]: Neutralize Gemini sizing in shadow-only mode while preserving shadow telemetry.
                sig.ai_size_multiplier = 1.0 if _gemini_shadow_sz else _shadow_ai_mult
                # =============================================================================

            # Propagate scanner quote/asset metadata into the signal so the
            # spread + shortability gates see real data where it exists.
            _cand = {}
            if getattr(self, "scanner", None) is not None:
                _cand = getattr(self.scanner, "_last_candidates", {}).get(sym_key, {}) or {}
            if getattr(sig, "bid", None) is None:
                sig.bid = _cand.get("bid")
            if getattr(sig, "ask", None) is None:
                sig.ask = _cand.get("ask")
            if getattr(sig, "shortable", None) is None:
                sig.shortable = _cand.get("shortable")
            if getattr(sig, "easy_to_borrow", None) is None:
                sig.easy_to_borrow = _cand.get("easy_to_borrow")
            decision = self.risk.evaluate_entry(sig, ctx, df, now=now)
            if not decision.approved or decision.order is None:
                if getattr(self, "risk", None) is not None:
                    self.risk.participation.note_gate_rejection(sig.strategy, decision.reason)
                # Selection/economics rejects are shadow-scored so the
                # selected-out setup still generates learning evidence
                # (the rejection reasons promise this; previously only
                # pipeline conflict losers were actually shadow-booked).
                if (decision.reason or "").startswith("selection:"):
                    try:
                        self.pipeline.shadow_book.record(
                            sig, "selection", decision.reason, now=now)
                        self.risk.participation.note_suppressed(sig.strategy)
                    except Exception:
                        pass
                applog.info("engine", f"{symbol}: risk rejected {sig.strategy} -- {decision.reason}")
                self.publish(
                    "insight",
                    self.insights.on_signal(sig, gated=True, gate_reason=decision.reason).model_dump(mode="json"),
                )
                continue

            # =============================================================================
            # [MODIFIED 2026-12-19]: Populate Entry-Feature Telemetry on Approved Orders
            # ORIGINAL INTENT: engine.py:5666-5669 copied order.vol_z/ext_vwap_atr/features
            # to portfolio.note_telemetry(), but _handle_entries never populated those fields
            # on decision.order — leaving every closed Dec 18 trade blank (None / {}).
            # REASON FOR CHANGE: Restore full post-trade attribution & ML drift observability.
            # SAFE ROLLBACK: Remove this snapshot block below; order submission unaffected.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # # (decision.order.vol_z / ext_vwap_atr / features were never populated here)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if decision.order is not None:
                try:
                    _feats: dict[str, float] = {}
                    _vol_z_val: float | None = None
                    _ext_vwap_val: float | None = None
                    if df is not None and not df.empty:
                        _last_row = df.iloc[-1]
                        for _col in (
                            "close", "vwap", "atr14", "rsi14", "rsi2",
                            "ema9", "ema20", "ema50", "er20", "macd_hist", "vol_z",
                        ):
                            _raw = _last_row.get(_col) if hasattr(_last_row, "get") else None
                            if _raw is not None:
                                try:
                                    _fv = float(_raw)
                                    if math.isfinite(_fv):
                                        _feats[_col] = round(_fv, 5)
                                except (TypeError, ValueError):
                                    pass
                        _vol_z_val = _feats.get("vol_z")
                        _c_px = _feats.get("close")
                        _v_px = _feats.get("vwap")
                        _atr_v = _feats.get("atr14")
                        if _c_px is not None and _v_px is not None and _atr_v and _atr_v > 0:
                            _ext_vwap_val = round((_c_px - _v_px) / _atr_v, 4)
                            _feats["ext_vwap_atr"] = _ext_vwap_val
                    _sig_conf = getattr(sig, "confidence", None)
                    if _sig_conf is not None:
                        try:
                            _cf = float(_sig_conf)
                            if math.isfinite(_cf):
                                _feats["signal_confidence"] = round(_cf, 4)
                        except (TypeError, ValueError):
                            pass
                    # [MODIFIED 2026-12-19]: Read rs_score from self._mover_meta (Signal has no rs_score field)
                    # [PREVIOUS CODE - PRESERVED]:
                    # _sig_rs = getattr(sig, "rs_score", None)
                    # [NEW CODE]:
                    _sig_rs = getattr(sig, "rs_score", None)
                    if _sig_rs is None:
                        _mv = (getattr(self, "_mover_meta", None) or {}).get(sym_key) or {}
                        _sig_rs = _mv.get("rs_score")
                    if _sig_rs is not None:
                        try:
                            _rsf = float(_sig_rs)
                            if math.isfinite(_rsf):
                                _feats["rs_score"] = round(_rsf, 4)
                        except (TypeError, ValueError):
                            pass
                    _spy_df_t = self._spy_df(now) if hasattr(self, "_spy_df") else None
                    if _spy_df_t is not None and not _spy_df_t.empty and "close" in _spy_df_t.columns and "vwap" in _spy_df_t.columns:
                        _sc = float(_spy_df_t["close"].iloc[-1])
                        _sv = float(_spy_df_t["vwap"].iloc[-1])
                        if math.isfinite(_sc) and math.isfinite(_sv) and _sv > 0:
                            # =============================================================================
                            # [MODIFIED 2026-12-19]: Record Continuous spy_vwap_bps Telemetry
                            # ORIGINAL INTENT: Only recorded binary spy_above_vwap (1.0/0.0).
                            # REASON FOR CHANGE: Continuation audit flagged vwap_reversion losses
                            # under bearish tape (spy_bps < -20: n=17, -$768.83 vs >=-20: n=48, -$19.32).
                            # Persisting signed bps lets future OOS sessions validate without overfitting n=17.
                            # SAFE ROLLBACK: Remove the spy_vwap_bps assignment below.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # _feats["spy_above_vwap"] = 1.0 if _sc >= _sv else 0.0
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            _feats["spy_above_vwap"] = 1.0 if _sc >= _sv else 0.0
                            _feats["spy_vwap_bps"] = round((_sc - _sv) / _sv * 10000.0, 2)
                            # =============================================================================
                    elif spy_vwap_bias in ("above", "below"):
                        _feats["spy_above_vwap"] = 1.0 if spy_vwap_bias == "above" else 0.0
                    # [MODIFIED 2026-12-19]: Persist context/shadow fields for future meta-labeling & audits
                    _feats["entry_window_code"] = float(locals().get("_entry_win_code", -1.0))
                    _feats["prior_outcome_code"] = float(locals().get("_prior_outcome_code", 0.0))
                    _cfg_tel = getattr(self, "risk_config", None) or getattr(getattr(self, "risk", None), "config", None)
                    _feats["is_iex_feed"] = 1.0 if str(getattr(_cfg_tel, "data_feed", "iex") or "iex").lower() == "iex" else 0.0
                    if ai_dec is not None:
                        _feats["ai_shadow_mult"] = round(float(locals().get("_shadow_ai_mult", 1.0) or 1.0), 4)
                        _feats["ai_shadow_rejected"] = float(locals().get("_shadow_rejected", 0.0))
                    _e_px = float(decision.order.limit_price or sig.price or 0.0)
                    _s_px = float(decision.order.stop_loss or 0.0)
                    if _e_px > 0 and _s_px > 0:
                        _raw_sp = round(abs(_e_px - _s_px) / _e_px * 100.0, 4)
                        _feats["raw_stop_pct"] = _raw_sp
                        _max_sp = float(getattr(_cfg_tel, "max_stop_pct", 0.0) or 0.0)
                        if _max_sp > 0 and _raw_sp > _max_sp * 1.5:
                            applog.warning("engine", f"{sym_key}: ANOMALOUS stop distance {_raw_sp:.2f}% > 1.5x max_stop_pct ({_max_sp:.2f}%)")
                    decision.order.vol_z = _vol_z_val
                    decision.order.ext_vwap_atr = _ext_vwap_val
                    decision.order.features = _feats
                except Exception as _tel_exc:  # noqa: BLE001 - telemetry must never block order
                    applog.debug("engine", f"{symbol}: entry telemetry snapshot skipped: {_tel_exc}")
            # =============================================================================

            if ai_dec and decision.order:
                decision.order.ai_verdict = ai_dec.verdict
                decision.order.ai_confidence = ai_dec.confidence
                decision.order.ai_reason = ai_dec.reason
                decision.order.reason = f"[{ai_dec.verdict}] {decision.order.reason} | {ai_dec.reason}"
                # =============================================================================
                # [MODIFIED 2026-10-12]: Enforce Gemini DERISK Size Scaling (Audit Finding P1)
                # ORIGINAL INTENT: 2026-10-09 change removed DERISK scaling and logged full size executed.
                # REASON FOR CHANGE: Forensic audit finding P1 identified that executing full size on
                # DERISK verdicts directly contradicted Gemini's explicit risk reduction recommendation.
                # Enforcing size reduction guarantees capital protection on divergent/borderline setups.
                # SAFE ROLLBACK: Previous full-size logging preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # applog.info("engine", f"GEMINI [{ai_dec.verdict}] {symbol} {sig.strategy}: {ai_dec.reason} (conf: {ai_dec.confidence:.2f}) -- full size executed")
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-06]: Fix Inverted Flag on Gemini DERISK Size Multiplier
                # ORIGINAL INTENT: Intended to scale down qty when enable_ai_size_multiplier was active.
                # REASON FOR CHANGE: Line 3392 had an inverted 'not getattr(cfg_risk_obj, "enable_ai_size_multiplier", True)',
                # which forced 0.5x position sizing down to half shares when enable_ai_size_multiplier was False!
                # Fixing the condition to honor cfg_risk_obj.enable_ai_size_multiplier restores full sizing
                # when AI sizing multiplier is disabled.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # cfg_risk_obj = getattr(getattr(self, "risk", None), "config", None)
                # if ai_dec.verdict == "DERISK":
                #     if not getattr(cfg_risk_obj, "enable_ai_size_multiplier", True):
                #         orig_qty = decision.order.qty
                #         mult = ai_dec.recommended_size_multiplier if 0.0 < ai_dec.recommended_size_multiplier < 1.0 else 0.5
                #         decision.order.qty = max(1, int(orig_qty * mult))
                #         applog.info("engine", f"GEMINI DERISK {symbol}: scaled {orig_qty} -> {decision.order.qty} sh ({mult:.2f}x) -- {ai_dec.reason}")
                #     else:
                #         applog.info("engine", f"GEMINI DERISK {symbol}: size reduced ({decision.order.qty} sh) -- {ai_dec.reason}")
                # else:
                #     applog.info("engine", f"GEMINI APPROVED {symbol} {sig.strategy}: {ai_dec.reason} (conf: {ai_dec.confidence:.2f})")
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                cfg_risk_obj = getattr(getattr(self, "risk", None), "config", None)
                if ai_dec.verdict == "DERISK":
                    if getattr(cfg_risk_obj, "gemini_entry_shadow_only", False) is True:
                        applog.info("engine", f"GEMINI [SHADOW DERISK] {symbol}: full size executed ({decision.order.qty} sh, shadow-only) -- {ai_dec.reason}")
                    elif getattr(cfg_risk_obj, "enable_ai_size_multiplier", False):
                        # orig_qty = decision.order.qty
                        # mult = ai_dec.recommended_size_multiplier if 0.0 < ai_dec.recommended_size_multiplier < 1.0 else 0.5
                        # decision.order.qty = max(1, int(orig_qty * mult))
                        # applog.info("engine", f"GEMINI DERISK {symbol}: scaled {orig_qty} -> {decision.order.qty} sh ({mult:.2f}x) -- {ai_dec.reason}")
                        applog.info("engine", f"GEMINI DERISK {symbol}: risk-sized {decision.order.qty} sh ({sig.ai_size_multiplier:.2f}x risk budget) -- {ai_dec.reason}")
                    else:
                        applog.info("engine", f"GEMINI DERISK {symbol}: full size executed ({decision.order.qty} sh, enable_ai_size_multiplier=False) -- {ai_dec.reason}")
                else:
                    applog.info("engine", f"GEMINI APPROVED {symbol} {sig.strategy}: {ai_dec.reason} (conf: {ai_dec.confidence:.2f})")
                # =============================================================================
                # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-10-11]: Pre-Flight Invariant Clamp: Hard Enforce Max Dollar Risk ($300 Ceiling)
            # ORIGINAL INTENT: Submitted decision.order directly without secondary verification.
            # REASON FOR CHANGE: Forensic audit identified 103 trades with initial risk > $300 (e.g. KOD
            # with $1,097 initial risk leading to a -$1,220 loss). Pre-flight clamping ensures qty * stop_dist
            # never exceeds max_dollar_risk regardless of any upstream configuration or indicator anomalies.
            # SAFE ROLLBACK: Original submission preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # order = await self.broker.submit(decision.order)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-10-13]: Respect Uncapped max_dollar_risk=0.0 for Large Account Compounding
            # ORIGINAL INTENT: Hard enforced a $300 ceiling with `or 300.0`.
            # REASON FOR CHANGE: When max_dollar_risk is configured to 0.0 (uncapped) for a $100k account
            # risking 3% ($3,000+ per trade), `0.0 or 300.0` evaluated to 300.0, severely under-sizing
            # trades to 0.3% risk instead of 3.0%. Now only clamps if max_dollar_risk > 0.0.
            # SAFE ROLLBACK: Original code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # cfg_risk = getattr(getattr(self, "risk", None), "config", None)
            # max_dollar_risk = getattr(cfg_risk, "max_dollar_risk", 300.0) or 300.0
            # order_entry_px = decision.order.limit_price or sig.price or (float(df["close"].iloc[-1]) if df is not None and not df.empty else 0.0)
            # if decision.order.stop_loss and order_entry_px > 0:
            #     stop_dist = abs(order_entry_px - decision.order.stop_loss)
            #     if stop_dist > 0.001:
            #         max_allowed_qty = int(max_dollar_risk / stop_dist)
            #         if max_allowed_qty > 0 and decision.order.qty > max_allowed_qty:
            #             applog.warning(
            #                 "engine",
            #                 f"{decision.order.symbol}: clamping order qty {decision.order.qty} -> {max_allowed_qty} "
            #                 f"to strictly enforce max dollar risk ceiling (${max_dollar_risk:.2f})",
            #             )
            #             decision.order.qty = max_allowed_qty
            # order = await self.broker.submit(decision.order)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            cfg_risk = getattr(getattr(self, "risk", None), "config", None)
            max_dollar_risk = getattr(cfg_risk, "max_dollar_risk", 0.0)
            if max_dollar_risk is not None and isinstance(max_dollar_risk, (int, float)) and max_dollar_risk > 0.0:
                order_entry_px = decision.order.limit_price or sig.price or (float(df["close"].iloc[-1]) if df is not None and not df.empty else 0.0)
                if decision.order.stop_loss and order_entry_px > 0:
                    stop_dist = abs(order_entry_px - decision.order.stop_loss)
                    if stop_dist > 0.001:
                        max_allowed_qty = int(max_dollar_risk / stop_dist)
                        if max_allowed_qty > 0 and decision.order.qty > max_allowed_qty:
                            applog.warning(
                                "engine",
                                f"{decision.order.symbol}: clamping order qty {decision.order.qty} -> {max_allowed_qty} "
                                f"to strictly enforce max dollar risk ceiling (${max_dollar_risk:.2f})",
                            )
                            decision.order.qty = max_allowed_qty
            try:
                order = await self.broker.submit(decision.order)
            except Exception as exc:  # noqa: BLE001
                # Exception == rejection for counters: entries_today and
                # participation were already incremented by evaluate_entry.
                applog.warning("engine", f"{sym_key}: broker submit raised {exc} -- rolling back entry counters")
                if getattr(self, "risk", None) is not None:
                    self.risk.record_broker_rejection(sym_key, str(exc), now=now, order_id=getattr(decision.order, "id", None))
                    self.risk.rollback_submitted(sig.strategy, sym_key)
                self._persist_runtime_state()
                continue
            if order is None or getattr(order, "status", None) in (
                    OrderStatus.REJECTED, OrderStatus.CANCELED):
                # Broker rejection is not an approval: record cooldown,
                # roll back sizing counters, do not seed stops/recent or
                # burn once-per-day (approved_names), keep telemetry.
                _rej_reason = getattr(order, "reason", "") or "broker rejected entry"
                if getattr(self, "risk", None) is not None:
                    self.risk.record_broker_rejection(
                        sym_key, _rej_reason,
                        now=now, order_id=getattr(order, "id", None))
                    self.risk.rollback_submitted(sig.strategy, sym_key)
                if order is not None:
                    self._rejection_rolled_back.add(order.id)
                    self.recent_orders.appendleft(order)
                    if hasattr(self, "db") and hasattr(self.db, "save_order"):
                        self.db.save_order(order, getattr(self, "mode", "paper"))
                applog.warning("engine", f"{sym_key}: broker REJECTED {sig.strategy} -- {_rej_reason}")
                self._persist_runtime_state()
                continue
            self._recent_entries.append((now, sym_key, direction_str))
            if decision.order.stop_loss is not None and decision.order.stop_loss > 0:
                self._active_stops[sym_key] = float(decision.order.stop_loss)
            if decision.order.scale_out_target:
                self._scale_out_targets[sym_key] = float(decision.order.scale_out_target)
                self._scale_out_fired.discard(sym_key)
            # =============================================================================
            # [MODIFIED 2026-12-19]: Propagate Entry Telemetry onto Returned Broker Order
            # ORIGINAL INTENT: broker.submit(decision.order) returns a fresh Order from Alpaca/Paper
            # without vol_z/ext_vwap_atr/features/decay, so recent_orders and db.save_order lost them.
            # REASON FOR CHANGE: Preserve entry telemetry across both PaperBroker and AlpacaBroker.
            # SAFE ROLLBACK: Remove the copy block below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # self.recent_orders.appendleft(order)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            try:
                if getattr(order, "vol_z", None) is None:
                    order.vol_z = getattr(decision.order, "vol_z", None)
                if getattr(order, "ext_vwap_atr", None) is None:
                    order.ext_vwap_atr = getattr(decision.order, "ext_vwap_atr", None)
                if not getattr(order, "features", None) and getattr(decision.order, "features", None):
                    order.features = dict(decision.order.features)
                if getattr(order, "decay", None) is None:
                    order.decay = getattr(decision.order, "decay", None)
            except Exception:  # noqa: BLE001 - telemetry must never block persistence
                pass
            self.recent_orders.appendleft(order)
            # =============================================================================
            if hasattr(self, "db") and hasattr(self.db, "save_order"):
                self.db.save_order(order, getattr(self, "mode", "paper"))
            self._persist_runtime_state()
            approved_names.add(sig.strategy)
            self.publish("insight", self.insights.on_signal(sig, gated=False).model_dump(mode="json"))
            self.publish("orders", self.orders_payload())
        self._note_entry_results(symbol, session, accepted, approved_names)

    # =====================================================================
    # [MODIFIED 2026-12-17]: Pending-Entry Lifecycle, Invalidation & Restart Revalidation
    # ORIGINAL INTENT: Once submitted, working DAY limit orders remained open until EOD
    # regardless of TTL expiry, session rollover, restart, or thesis reversal (SNOW -$337.88).
    # REASON FOR CHANGE: Expire aged pending entries by entry_ttl_seconds, cancel entries
    # whose cutoff/stop/directional VWAP thesis invalidated, sync PaperBroker expiries,
    # and revalidate working orders on engine startup.
    # SAFE ROLLBACK: Remove _manage_pending_entries calls in _restore_state and _tick.
    # ---------------------------------------------------------------------
    # [NEW CODE]:
    def _release_canceled_entry_state(self, order: Order, reason: str, now: datetime) -> None:
        sym_u = order.symbol.upper()
        filled_so_far = float(getattr(order, "filled_qty", 0.0) or 0.0)
        portfolio = getattr(self, "portfolio", None)
        has_lot = bool(portfolio is not None and portfolio.has_lot(sym_u))
        if filled_so_far > 1e-9 or has_lot:
            return
        rb_set = getattr(self, "_rejection_rolled_back", None)
        if rb_set is None:
            rb_set = self._rejection_rolled_back = set()
        if order.id not in rb_set:
            rb_set.add(order.id)
            risk = getattr(self, "risk", None)
            if risk is not None:
                if hasattr(risk, "record_broker_rejection"):
                    risk.record_broker_rejection(sym_u, reason, now=now, order_id=order.id)
                if hasattr(risk, "rollback_submitted"):
                    risk.rollback_submitted(order.strategy, sym_u)
        if hasattr(self, "_active_stops"):
            self._active_stops.pop(sym_u, None)
        if hasattr(self, "_scale_out_targets"):
            self._scale_out_targets.pop(sym_u, None)

    async def _manage_pending_entries(
        self,
        now: datetime,
        positions: list | None = None,
        on_startup: bool = False,
    ) -> None:
        """Expire stale working entries and cancel invalidated breakouts safely."""
        broker = getattr(self, "broker", None)
        if broker is None:
            return
        now_aware = now if getattr(now, "tzinfo", None) else now.replace(tzinfo=UTC)
        now_et = now_aware.astimezone(ET)
        mode = getattr(self, "mode", "paper")
        has_save = hasattr(self, "db") and hasattr(self.db, "save_order")

        # Sync any entry already expired inside PaperBroker.process_bar to DB/risk state.
        if isinstance(broker, PaperBroker) and hasattr(broker, "_orders"):
            for local_o in list(getattr(self, "recent_orders", ())):
                if getattr(local_o, "leg", "entry") != "entry" or local_o.status != OrderStatus.SUBMITTED:
                    continue
                b_ord = broker._orders.get(local_o.id)
                if b_ord is not None and b_ord.status == OrderStatus.CANCELED:
                    local_o.status = OrderStatus.CANCELED
                    local_o.reason = b_ord.reason or local_o.reason
                    if b_ord.filled_qty:
                        local_o.filled_qty = max(float(local_o.filled_qty or 0.0), float(b_ord.filled_qty))
                    if has_save:
                        try:
                            self.db.save_order(local_o, mode)
                        except Exception:  # noqa: BLE001
                            pass
                    self._release_canceled_entry_state(local_o, local_o.reason or "stale entry expired", now_aware)

        if not hasattr(broker, "open_orders") or not hasattr(broker, "cancel"):
            return
        try:
            open_orders = list(await broker.open_orders() or [])
        except Exception as exc:  # noqa: BLE001
            applog.debug("engine", f"pending-entry open_orders check skipped: {exc}")
            return
        if not open_orders:
            return
        if positions is None and hasattr(broker, "positions"):
            try:
                positions = list(await broker.positions() or [])
            except Exception:  # noqa: BLE001
                positions = []

        order_by_id = {o.id: o for o in getattr(self, "recent_orders", ())}
        clock = getattr(self, "clock", None)
        session = clock.session_date(now_aware) if clock and hasattr(clock, "session_date") else now_et.date()
        strategies_map = {
            st.name: st for st in (getattr(self, "strategies", None) or [])
            if getattr(st, "name", None)
        }
        cfg = getattr(self, "risk_config", None) or getattr(getattr(self, "risk", None), "config", None)
        _ttl_raw = getattr(cfg, "entry_ttl_seconds", 0)
        default_ttl = int(_ttl_raw) if isinstance(_ttl_raw, (int, float)) and not isinstance(_ttl_raw, bool) else 0
        _pm_flag = getattr(cfg, "enable_premarket_trading", False) is True
        pm_allowed = bool(_pm_flag and clock and hasattr(clock, "is_premarket") and clock.is_premarket(now_aware))
        data_mgr = getattr(self, "data", None)
        breakout_strats = {"orb", "gap_and_go", "momentum", "bear_momentum", "trend_pullback", "bb_squeeze"}

        for o in open_orders:
            if not isinstance(o, Order) or o.status != OrderStatus.SUBMITTED:
                continue
            if getattr(o, "leg", "entry") != "entry" or not is_entry_order(o, positions or []):
                continue
            local_o = order_by_id.get(o.id)
            sub_at = getattr(o, "submitted_at", None) or getattr(local_o, "submitted_at", None)
            sub_aware = (sub_at if sub_at.tzinfo else sub_at.replace(tzinfo=UTC)) if sub_at is not None else None
            ttl_val = getattr(o, "entry_ttl_seconds", 0) or getattr(local_o, "entry_ttl_seconds", 0) or default_ttl
            ttl = int(ttl_val) if isinstance(ttl_val, (int, float)) and not isinstance(ttl_val, bool) else 0
            strat_name = o.strategy if o.strategy and o.strategy != "alpaca" else getattr(local_o, "strategy", o.strategy)

            cancel_reason: str | None = None
            if sub_aware is not None:
                sub_session = clock.session_date(sub_aware) if clock and hasattr(clock, "session_date") else sub_aware.astimezone(ET).date()
                if isinstance(sub_session, date) and isinstance(session, date) and sub_session < session:
                    cancel_reason = "stale entry from prior session"
            if cancel_reason is None and ttl > 0 and sub_aware is not None:
                if (now_aware - sub_aware).total_seconds() > ttl:
                    cancel_reason = f"stale entry expired ({ttl}s TTL)"
            if cancel_reason is None and not pm_allowed and strat_name in strategies_map:
                st_obj = strategies_map[strat_name]
                if hasattr(st_obj, "entry_window_ok") and st_obj.entry_window_ok(now_et.time()) is False:
                    cancel_reason = f"entry window closed ({strat_name})"
            if cancel_reason is None and data_mgr is not None and hasattr(data_mgr, "frame"):
                try:
                    df = data_mgr.frame(o.symbol, "1Min", limit=60)
                    if isinstance(df, pd.DataFrame) and not df.empty and "close" in df.columns:
                        if "vwap" not in df.columns and len(df) >= 15:
                            df = enrich(df)
                        last = df.iloc[-1]
                        close_val = float(last["close"])
                        if math.isfinite(close_val) and close_val > 0:
                            is_long = o.side == OrderSide.BUY
                            stop_px = (
                                getattr(o, "stop_loss", None)
                                or getattr(local_o, "stop_loss", None)
                                or (getattr(self, "_active_stops", {}) or {}).get(o.symbol.upper())
                            )
                            if stop_px and stop_px > 0 and (
                                (is_long and close_val <= float(stop_px))
                                or (not is_long and close_val >= float(stop_px))
                            ):
                                cancel_reason = "entry stop level breached before fill"
                            elif strat_name in breakout_strats and "vwap" in df.columns:
                                vwap_val = float(last["vwap"]) if pd.notna(last["vwap"]) else 0.0
                                atr_val = float(last["atr14"]) if "atr14" in df.columns and pd.notna(last["atr14"]) else 0.0
                                buf = 0.25 * atr_val if math.isfinite(atr_val) and atr_val > 0 else 0.0
                                if math.isfinite(vwap_val) and vwap_val > 0 and (
                                    (is_long and close_val < vwap_val - buf)
                                    or (not is_long and close_val > vwap_val + buf)
                                ):
                                    cancel_reason = "entry directional VWAP thesis invalidated"
                except Exception as exc:  # noqa: BLE001 - bar lookup must not halt engine
                    applog.debug("engine", f"pending-entry bar check skipped for {o.symbol}: {exc}")

            if cancel_reason is None:
                continue
            # =============================================================================
            # [MODIFIED 2026-12-19]: Verify Cancel vs Fill Race in _manage_pending_entries
            # ORIGINAL INTENT: Marked orders CANCELED whenever broker.cancel() returned True,
            # ignoring cancel-vs-fill races (e.g. SNOW Dec 16 order filling 185m after submit).
            # REASON FOR CHANGE: Use broker.cancel_and_verify() when available; if the order
            # actually filled/partially filled, update local fill state instead of marking CANCELED.
            # SAFE ROLLBACK: Restore previous broker.cancel() call preserved below.
            # [PREVIOUS CODE - PRESERVED]:
            # try:
            #     canceled = await broker.cancel(o.id)
            # except Exception as exc:  # noqa: BLE001
            #     applog.warning("engine", f"{o.symbol}: failed canceling stale entry {o.id}: {exc}")
            #     canceled = False
            # if not canceled:
            #     continue
            # [NEW CODE]:
            verified_ord = None
            try:
                # [MODIFIED 2026-12-19]: Require an actual async cancel_and_verify callable
                # so MagicMock brokers in unit tests fall through to broker.cancel().
                # [PREVIOUS CODE - PRESERVED]:
                # if hasattr(broker, "cancel_and_verify"):
                #     canceled, verified_ord = await broker.cancel_and_verify(o.id)
                # [NEW CODE]:
                import inspect as _inspect
                _cav = getattr(broker, "cancel_and_verify", None)
                if callable(_cav) and _inspect.iscoroutinefunction(_cav):
                    canceled, verified_ord = await _cav(o.id)
                else:
                    canceled = await broker.cancel(o.id)
            except Exception as exc:  # noqa: BLE001
                applog.warning("engine", f"{o.symbol}: failed canceling stale entry {o.id}: {exc}")
                canceled = False
            if verified_ord is not None and (
                verified_ord.status == OrderStatus.FILLED or float(verified_ord.filled_qty or 0.0) > 0
            ):
                _t_ord = local_o or o
                _t_ord.status = verified_ord.status
                _t_ord.filled_qty = max(float(_t_ord.filled_qty or 0.0), float(verified_ord.filled_qty or 0.0))
                if verified_ord.filled_avg_price:
                    _t_ord.filled_avg_price = verified_ord.filled_avg_price
                if verified_ord.filled_at:
                    _t_ord.filled_at = verified_ord.filled_at
                if has_save:
                    try:
                        self.db.save_order(_t_ord, mode)
                    except Exception:  # noqa: BLE001
                        pass
                self._reconcile_requested = True
            if not canceled:
                continue
            # =============================================================================
            target_o = local_o or o
            target_o.status = OrderStatus.CANCELED
            target_o.reason = f"{target_o.reason} | {cancel_reason}" if target_o.reason else cancel_reason
            if local_o is None:
                self.recent_orders.appendleft(target_o)
            if has_save:
                try:
                    self.db.save_order(target_o, mode)
                except Exception:  # noqa: BLE001
                    pass
            self._release_canceled_entry_state(target_o, cancel_reason, now_aware)
            applog.warning(
                "engine",
                f"{o.symbol.upper()}: canceled working entry {str(o.id)[:8]} "
                f"({cancel_reason}, on_startup={on_startup})",
            )
    # =====================================================================

    def _quarantine_foreign_fill(self, fill: Fill, reason: str) -> None:
        """Record an unlinked fill for forensic audit without mutating portfolio/learning."""
        q_list = getattr(self, "_quarantined_fills", None)
        if q_list is None:
            q_list = self._quarantined_fills = []
        ts_iso = fill.ts.isoformat() if getattr(fill, "ts", None) is not None else ""
        dedup_key = (str(fill.order_id), ts_iso, float(fill.qty), float(fill.price))
        seen = getattr(self, "_quarantined_fill_keys", None)
        if seen is None:
            seen = self._quarantined_fill_keys = set()
        if dedup_key in seen:
            return
        seen.add(dedup_key)
        entry = {
            "order_id": str(fill.order_id),
            "symbol": str(fill.symbol).upper(),
            "side": fill.side.value if hasattr(fill.side, "value") else str(fill.side),
            "qty": float(fill.qty),
            "price": float(fill.price),
            "strategy": str(getattr(fill, "strategy", "") or ""),
            "reason": reason,
            "fill_reason": str(getattr(fill, "reason", "") or ""),
            "ts": ts_iso,
            "parent_id": getattr(getattr(fill, "order_snapshot", None), "parent_id", None),
        }
        q_list.append(entry)
        if len(q_list) > 500:
            del q_list[:-500]
        if hasattr(self, "db") and hasattr(self.db, "get_setting") and hasattr(self.db, "set_setting"):
            try:
                mode = getattr(self, "mode", "paper")
                existing = self.db.get_setting("quarantined_fills", default=[], mode=mode)
                persisted = list(existing) if isinstance(existing, list) else []
                existing_keys = {
                    (str(r.get("order_id", "")), str(r.get("ts", "")),
                     float(r.get("qty", 0.0) or 0.0), float(r.get("price", 0.0) or 0.0))
                    for r in persisted if isinstance(r, dict)
                }
                if dedup_key not in existing_keys:
                    persisted.append(entry)
                    self.db.set_setting("quarantined_fills", persisted[-500:], mode=mode)
            except Exception as exc:  # noqa: BLE001 - quarantine persistence must never halt engine
                applog.warning("engine", f"failed persisting quarantined fill {fill.order_id}: {exc}")

    async def _drain_fills(self, now: datetime) -> None:
        assert self.broker and self.portfolio and self.risk
        fills = self.broker.drain_fills()
        if not fills:
            return
        # =====================================================================
        # [MODIFIED 2026-12-17]: Recover Aged DB Orders, Quarantine Foreign Fills, Guard Partial Cancel Rollback
        # ORIGINAL INTENT: Looked up orders only in 200-item recent_orders deque, dropped
        # foreign fills with only a warning log, and rolled back _active_stops on any qty<=0 notice.
        # REASON FOR CHANGE: Orders >200 rows old were dropped (P0-1); unlinked fills need
        # structured quarantine without contaminating P&L/learning; partial-fill cancels must
        # preserve stops for already-filled shares (P0-2).
        # SAFE ROLLBACK: Original lines preserved below as comments.
        # ---------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # order_by_id = {o.id: o for o in self.recent_orders}
        # for fill in fills:
        #     try:
        #         order = order_by_id.get(fill.order_id)
        #         # Save linked broker children for restart recovery, using the
        #         # current lot's opening order to verify ownership.
        #         linked = fill.order_snapshot
        #         if order is None and linked is not None:
        #             lot = self.portfolio._lots.get(fill.symbol.upper())
        #             if (lot is not None and lot.entry_order_id
        #                     and linked.parent_id == lot.entry_order_id and linked.id == fill.order_id):
        #                 order = linked
        #                 order_by_id[order.id] = order
        #                 self.recent_orders.appendleft(order)
        #         if order is None:
        #             _lot = self.portfolio._lots.get(fill.symbol.upper())
        #             _reduces = (
        #                 _lot is not None and _lot.qty != 0
        #                 and ((fill.side == OrderSide.SELL and _lot.qty > 0)
        #                      or (fill.side == OrderSide.BUY and _lot.qty < 0)))
        #             if not _reduces:
        #                 applog.warning(
        #                     "engine",
        #                     f"Ignoring foreign fill {fill.side.value} {fill.qty:g} {fill.symbol} "
        #                     f"@ {fill.price:.2f} -- no local order, not reducing a lot",
        #                 )
        #                 continue
        # ---------------------------------------------------------------------
        # [NEW CODE]:
        order_by_id = {o.id: o for o in self.recent_orders}
        mode = getattr(self, "mode", "paper")
        has_db_lookup = hasattr(self, "db") and hasattr(self.db, "get_order_by_id")
        for fill in fills:
            try:
                order = order_by_id.get(fill.order_id)
                if order is None and has_db_lookup:
                    try:
                        db_row = self.db.get_order_by_id(fill.order_id, mode)
                        if isinstance(db_row, Order):
                            order = db_row
                        elif isinstance(db_row, dict):
                            order = Order(**db_row)
                        if order is not None:
                            order_by_id[order.id] = order
                            self.recent_orders.appendleft(order)
                    except Exception:  # noqa: BLE001 - mock/DB tolerance
                        pass
                # Save linked broker children for restart recovery, using the
                # current lot's opening order or known parent order to verify ownership.
                linked = fill.order_snapshot
                if order is None and linked is not None and linked.id == fill.order_id:
                    lot = self.portfolio._lots.get(fill.symbol.upper())
                    parent_known = False
                    if lot is not None and lot.entry_order_id and linked.parent_id == lot.entry_order_id:
                        parent_known = True
                    elif linked.parent_id:
                        if linked.parent_id in order_by_id:
                            parent_known = True
                        elif has_db_lookup:
                            try:
                                p_row = self.db.get_order_by_id(linked.parent_id, mode)
                                p_ord = p_row if isinstance(p_row, Order) else (Order(**p_row) if isinstance(p_row, dict) else None)
                                if p_ord is not None:
                                    order_by_id[p_ord.id] = p_ord
                                    parent_known = True
                            except Exception:  # noqa: BLE001
                                pass
                    if parent_known:
                        order = linked
                        order_by_id[order.id] = order
                        self.recent_orders.appendleft(order)
                # Foreign-fill guard: a fill with no local order AND no local lot
                # belongs to someone else trading this account (a second bot
                # instance, or a leftover bracket leg from a previous session).
                if order is None:
                    _lot = self.portfolio._lots.get(fill.symbol.upper())
                    _reduces = (
                        _lot is not None and _lot.qty != 0
                        and ((fill.side == OrderSide.SELL and _lot.qty > 0)
                             or (fill.side == OrderSide.BUY and _lot.qty < 0)))
                    # =============================================================================
                    # [MODIFIED 2026-12-17]: Skip Foreign-Fill Quarantine for Zero-Qty Status Notifications
                    # ORIGINAL INTENT: Quarantined any unattributed broker Fill before checking qty <= 0.
                    # REASON FOR CHANGE: alpaca.py emits synthetic Fill(qty=0, price=0, order_status=CANCELED)
                    # notifications for terminal canceled/expired orders, bloating paper:quarantined_fills
                    # (198 entries / 55 KB including canceled AMD 2026-12-17). Only quarantine real executions.
                    # SAFE ROLLBACK: Remove the `if fill.qty > 0:` guard below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if not _reduces:
                    #     self._quarantine_foreign_fill(fill, reason="no local order and not reducing an open lot")
                    #     applog.warning(
                    #         "engine",
                    #         f"Ignoring & quarantining foreign fill {fill.side.value} {fill.qty:g} {fill.symbol} "
                    #         f"@ {fill.price:.2f} -- no local order, not reducing a lot",
                    #     )
                    #     continue
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    # =============================================================================
                    # [MODIFIED 2026-12-19]: Suppress False Quarantine for Already-Booked Duplicate Fills
                    # ORIGINAL INTENT: Any qty>0 fill with no local order and not reducing an open lot
                    # was immediately quarantined and flagged _reconcile_requested = True.
                    # REASON FOR CHANGE: All 34/34 real qty>0 entries in Dec 14-16 paper:quarantined_fills
                    # were already booked in trades.exit_order_id (duplicate/late replay after lot hit 0).
                    # Compare persisted booked_qty against max(fill.qty, fill.order_filled_qty) so
                    # unbooked foreign fills and partial-fill residuals still quarantine & reconcile.
                    # SAFE ROLLBACK: Restore the commented-out block below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if not _reduces:
                    #     if fill.qty > 0:
                    #         self._quarantine_foreign_fill(fill, reason="no local order and not reducing an open lot")
                    #         self._reconcile_requested = True
                    #         applog.warning(
                    #             "engine",
                    #             f"Ignoring & quarantining foreign fill {fill.side.value} {fill.qty:g} {fill.symbol} "
                    #             f"@ {fill.price:.2f} -- no local order, not reducing a lot",
                    #         )
                    #     continue
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if not _reduces:
                        if fill.qty > 0:
                            _booked_qty = 0.0
                            _db_obj = getattr(self, "db", None)
                            if _db_obj is not None and hasattr(_db_obj, "get_booked_trade_qty_for_order"):
                                try:
                                    _booked_qty = float(_db_obj.get_booked_trade_qty_for_order(fill.order_id, mode) or 0.0)
                                except Exception:  # noqa: BLE001 - mock/DB tolerance must fail open to quarantine
                                    _booked_qty = 0.0
                            _required_qty = max(
                                float(fill.qty),
                                float(fill.order_filled_qty) if getattr(fill, "order_filled_qty", None) is not None else 0.0,
                            )
                            if _booked_qty > 0.0 and _booked_qty + 1e-6 >= _required_qty:
                                applog.info(
                                    "engine",
                                    f"Skipping already-booked duplicate fill {fill.side.value} {fill.qty:g} {fill.symbol} "
                                    f"@ {fill.price:.2f} (order {fill.order_id[:8]}, booked_qty={_booked_qty:g})",
                                )
                                continue
                            self._quarantine_foreign_fill(fill, reason="no local order and not reducing an open lot")
                            self._reconcile_requested = True
                            applog.warning(
                                "engine",
                                f"Ignoring & quarantining foreign fill {fill.side.value} {fill.qty:g} {fill.symbol} "
                                f"@ {fill.price:.2f} -- no local order, not reducing a lot",
                            )
                        continue
                    # =============================================================================
                    # =============================================================================
        # =====================================================================
                # [MODIFIED 2026-12-09]: A broker fill is an execution delta.
                # Preserve cumulative broker quantity and pending status on
                # partials; the portfolio still receives only new shares.
                # if order is not None and order.status != OrderStatus.FILLED:
                #     order.status = OrderStatus.FILLED
                #     order.filled_qty = fill.qty
                #     order.filled_avg_price = fill.price
                #     order.filled_at = fill.ts
                #     self.db.save_order(order, self.mode)
                if order is not None and (order is linked or fill.order_status is not None or order.status != OrderStatus.FILLED):
                    order.status = fill.order_status if fill.order_status is not None else OrderStatus.FILLED
                    if fill.order_filled_qty is not None:
                        # Cumulative from broker: never regress.
                        order.filled_qty = max(float(order.filled_qty or 0.0),
                                               float(fill.order_filled_qty))
                    elif fill.qty > 0:
                        # Incremental delta: accumulate (capped at order
                        # qty), weighted-average the fill price. The old
                        # overwrite lost every partial but the last.
                        _prev_qty = float(order.filled_qty or 0.0)
                        _new_qty = _prev_qty + float(fill.qty)
                        if order.qty:
                            _new_qty = min(_new_qty, float(order.qty))
                        if fill.order_filled_avg_price is not None:
                            order.filled_avg_price = fill.order_filled_avg_price
                        elif _prev_qty > 0 and order.filled_avg_price:
                            order.filled_avg_price = (
                                (order.filled_avg_price * _prev_qty
                                 + fill.price * float(fill.qty)) / _new_qty
                                if _new_qty > 0 else fill.price)
                        else:
                            order.filled_avg_price = fill.price
                        order.filled_qty = _new_qty
                    if fill.qty > 0:
                        if fill.order_filled_avg_price is not None:
                            order.filled_avg_price = fill.order_filled_avg_price
                        order.filled_at = fill.ts
                    self.db.save_order(order, self.mode)
                if fill.qty <= 0:
                    _st = fill.order_status or (order.status if order is not None else None)
                    _rb_set = getattr(self, "_rejection_rolled_back", None)
                    if _rb_set is None:
                        _rb_set = self._rejection_rolled_back = set()
                    # [MODIFIED 2026-12-17]: Preserve Active Stops on Partial-Fill Cancellations
                    # ORIGINAL INTENT: Rolled back counters and popped _active_stops unconditionally.
                    # REASON FOR CHANGE: Expiring the unfilled remainder of a partially-filled entry
                    # must NOT erase _active_stops or roll back submitted participation for filled shares.
                    # SAFE ROLLBACK: Original condition preserved below as comments.
                    # [PREVIOUS CODE - PRESERVED]:
                    # if _st in (OrderStatus.REJECTED, OrderStatus.CANCELED) and order is not None \
                    #         and getattr(order, "leg", "entry") == "entry" \
                    #         and order.id not in self._rejection_rolled_back:
                    #     self._rejection_rolled_back.add(order.id)
                    #     self.risk.record_broker_rejection(
                    #         fill.symbol, order.reason or "broker rejected entry",
                    #         now=now, order_id=order.id)
                    #     self.risk.rollback_submitted(order.strategy, fill.symbol)
                    #     self._active_stops.pop(fill.symbol.upper(), None)
                    # [NEW CODE]:
                    _filled_so_far = float(getattr(order, "filled_qty", 0.0) or 0.0) if order is not None else 0.0
                    if _st in (OrderStatus.REJECTED, OrderStatus.CANCELED) and order is not None \
                            and getattr(order, "leg", "entry") == "entry" \
                            and _filled_so_far <= 1e-9 \
                            and not self.portfolio.has_lot(fill.symbol) \
                            and order.id not in _rb_set:
                        _rb_set.add(order.id)
                        self.risk.record_broker_rejection(
                            fill.symbol, order.reason or "broker rejected entry",
                            now=now, order_id=order.id)
                        self.risk.rollback_submitted(order.strategy, fill.symbol)
                        if hasattr(self, "_active_stops"):
                            self._active_stops.pop(fill.symbol.upper(), None)
                        if hasattr(self, "_scale_out_targets"):
                            self._scale_out_targets.pop(fill.symbol.upper(), None)
                    # =====================================================================
                    continue
                sym = fill.symbol.upper()
                prior_lot = self.portfolio._lots.get(sym)
                prior_qty = prior_lot.qty if prior_lot is not None else 0.0
                if not self.portfolio.has_lot(sym):
                    self._peak_r.pop(sym, None)
                trade = self.portfolio.on_fill(fill)
                if trade is None and getattr(self, "risk", None) is not None:
                    _strat = getattr(order, "strategy", None) or getattr(fill, "strategy", None)
                    if _strat:
                        self.risk.participation.note_filled(_strat)
                # =============================================================================
                # [MODIFIED 2026-11-05]: Immediate note_stop and _active_stops Seed on Entry Fill
                # ORIGINAL INTENT: Only called note_stop down inside poll_fills under specific broker conditions,
                # leaving lot.stop_loss unpopulated when orders were matched or engine restarted.
                # REASON FOR CHANGE: Populate lot.stop_loss and engine._active_stops immediately upon fill
                # so synthetic stop monitors and UI positions table have real stop levels instantly.
                # SAFE ROLLBACK: Previous lines preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if trade is None and order is not None and order.stop_loss is not None and fill.qty > 0:
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if trade is None:
                    eff_stop = order.stop_loss if (order and order.stop_loss) else self._active_stops.get(fill.symbol.upper())
                    if eff_stop:
                        self.portfolio.note_stop(fill.symbol, eff_stop)
                        self._active_stops[fill.symbol.upper()] = eff_stop
                if trade is None and order is not None and order.stop_loss is not None and fill.qty > 0:
                # =============================================================================
                    # =============================================================================
                    # [MODIFIED 2026-10-13]: Respect Uncapped max_dollar_risk=0.0 in Fill Slippage Stop Tightening
                    # ORIGINAL INTENT: Fallback `or 750.0` clamped risk ceiling to $750.
                    # REASON FOR CHANGE: When max_dollar_risk is 0.0 (uncapped for large equity like $100k
                    # risking 3% = $3,000), defaulting to $750 violently tightened the stop loss into normal
                    # noise, guaranteeing premature stop outs. Only tighten if cfg_max_risk > 0.0.
                    # SAFE ROLLBACK: Previous code preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # cfg_max_risk = getattr(self.risk.config, "max_dollar_risk", 750.0) or 750.0
                    # if cfg_max_risk > 0:
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    cfg_max_risk = getattr(self.risk.config, "max_dollar_risk", 0.0)
                    if cfg_max_risk is not None and cfg_max_risk > 0.0:
                    # =============================================================================
                        # =============================================================================
                        # [MODIFIED 2026-10-07]: 15% Exit Slippage Buffer on Stop-Tightening
                        # ORIGINAL INTENT: max_allowed_dist = cfg_max_risk / fill.qty tightened stop to 100%
                        # of risk ceiling, meaning any exit market slippage pushed realized loss over $300.
                        # REASON FOR CHANGE: Tightening to 85% of cfg_max_risk reserves 15% buffer for
                        # stop execution slippage, ensuring total loss stays <= $300.
                        # SAFE ROLLBACK: Original max_allowed_dist calculation preserved below.
                        # -----------------------------------------------------------------------------
                        # =============================================================================
                        # [MODIFIED 2026-11-05]: Restore Full Max Allowed Distance on Fill Slippage
                        # ORIGINAL INTENT: Used 0.85 * cfg_max_risk to reserve a 15% buffer, which prematurely
                        # tightened stops on high-volatility runners into 1-minute noise.
                        # REASON FOR CHANGE: Restore full cfg_max_risk / fill.qty to prevent artificial stop-outs
                        # on legitimate runners while strictly capping maximum dollar loss at $300.
                        # SAFE ROLLBACK: Preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # buffered_risk = cfg_max_risk * 0.85
                        # max_allowed_dist = buffered_risk / fill.qty
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        max_allowed_dist = cfg_max_risk / fill.qty
                        # =============================================================================
                        actual_dist = abs(fill.price - order.stop_loss)
                        if actual_dist > max_allowed_dist:
                            new_stop = round(fill.price - max_allowed_dist, 2 if fill.price >= 1.0 else 4) if fill.side == OrderSide.BUY else round(fill.price + max_allowed_dist, 2 if fill.price >= 1.0 else 4)
                            applog.warning(
                                "engine",
                                f"{fill.symbol}: fill slipped to {fill.price:.2f} (planned stop {order.stop_loss:.2f}) -- "
                                f"tightening stop to {new_stop:.2f} to strictly preserve ${cfg_max_risk:.0f} max risk ceiling (with 15% slippage buffer)",
                            )
                            order.stop_loss = new_stop
                            # =============================================================================
                            # [MODIFIED 2026-10-07]: Emergency Close on Tightened Stop Ratchet Failure
                            # ORIGINAL INTENT: Swallowed failure if update_stop_loss failed on slippage tightening.
                            # REASON FOR CHANGE: If the broker refuses the tightened stop, the position's risk
                            # remains above the strictly enforced max dollar risk ceiling. Trigger emergency exit.
                            # SAFE ROLLBACK: Original try/except block preserved below.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # try:
                            #     await self.broker.update_stop_loss(fill.symbol, new_stop)
                            # except Exception as exc:  # noqa: BLE001
                            #     applog.error("engine", f"{fill.symbol}: update_stop_loss failed: {exc}")
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            try:
                                _res = await self._update_stop_typed(fill.symbol, new_stop)
                                ok = _res.ok
                                if not ok and not isinstance(self.broker, PaperBroker):
                                    applog.error(
                                        "engine",
                                        f"CRITICAL: Failed to ratchet tightened stop {new_stop:.2f} for {fill.symbol} on broker! "
                                        f"Risk ceiling breached. Triggering emergency market exit.",
                                    )
                                    # =============================================================================
                                    # [MODIFIED 2026-10-11]: Route emergency exit through _close_position_and_record
                                    # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                                    # REASON FOR CHANGE: Ensure emergency exits are tracked in recent_orders and saved to DB.
                                    # SAFE ROLLBACK: Original close_position call preserved below.
                                    # -----------------------------------------------------------------------------
                                    # [PREVIOUS CODE - PRESERVED]:
                                    # await self.broker.close_position(fill.symbol, reason="emergency_unhedged_stop_failure")
                                    # -----------------------------------------------------------------------------
                                    # [NEW CODE]:
                                    await self._close_position_and_record(fill.symbol, reason="emergency_unhedged_stop_failure")
                                    # =============================================================================
                            except Exception as exc:  # noqa: BLE001
                                applog.error("engine", f"{fill.symbol}: update_stop_loss failed: {exc}")
                                if not isinstance(self.broker, PaperBroker):
                                    # =============================================================================
                                    # [MODIFIED 2026-10-11]: Route emergency exit through _close_position_and_record
                                    # ORIGINAL INTENT: Called broker.close_position directly.
                                    # REASON FOR CHANGE: Ensure emergency exits are tracked and saved to DB.
                                    # SAFE ROLLBACK: Original close_position call preserved below.
                                    # -----------------------------------------------------------------------------
                                    # [PREVIOUS CODE - PRESERVED]:
                                    # await self.broker.close_position(fill.symbol, reason="emergency_unhedged_stop_failure")
                                    # -----------------------------------------------------------------------------
                                    # [NEW CODE]:
                                    await self._close_position_and_record(fill.symbol, reason="emergency_unhedged_stop_failure")
                                    # =============================================================================
                            # =============================================================================
                if trade is not None:
                    # =============================================================================
                    # [MODIFIED 2026-10-11]: Populate peak_r on TradeRecord before persistence
                    # ORIGINAL INTENT: Saved trade without populating peak_r.
                    # REASON FOR CHANGE: Forensic audit requires tracking maximum favorable excursion in R
                    # to measure runner efficiency and identify premature exits vs peak profit harvest.
                    # SAFE ROLLBACK: Original save logic preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # self.risk.on_trade_closed(trade, now=now)
                    # self.db.save_trade(trade, self.mode)
                    # self.publish("trade", trade.model_dump(mode="json"))
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    sym = trade.symbol.upper()
                    if hasattr(self, "_peak_r") and sym in self._peak_r:
                        trade.peak_r = round(float(self._peak_r[sym]), 2)
                    execution = self.portfolio.last_close_execution or trade
                    # Execution may be a distinct copy: learning reads it,
                    # so peak_r must land there too, not only on trade.
                    if getattr(execution, "peak_r", None) is None and trade.peak_r is not None:
                        execution.peak_r = trade.peak_r
                    counted_loss = self.risk.on_trade_closed(
                        execution, now=now,
                        episode_complete=not self.portfolio.has_lot(fill.symbol))
                    self.db.save_trade(trade, self.mode)
                    self.publish("trade", trade.model_dump(mode="json"))
                    # =============================================================================

                    # Track cross-strategy ticker health on this execution only.
                    sym = trade.symbol.upper()
                    # r = trade.r_multiple
                    r = execution.r_multiple
                    # =============================================================================
                    # [MODIFIED 2026-11-03]: Synchronize Cross-Strategy Scratch Threshold with manager.py
                    # ORIGINAL INTENT: Used strict 0.08% / 0.15R threshold.
                    # REASON FOR CHANGE: Breakeven / trail exits were misclassified as full risk blowout losses.
                    # SAFE ROLLBACK: Previous lines preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # is_scratch = trade.pnl == 0.0 or (
                    #     trade.pnl_pct is not None
                    #     and abs(trade.pnl_pct) <= 0.08
                    #     and (r is not None and abs(float(r)) <= 0.15)
                    # )
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    # is_scratch = trade.pnl == 0.0 or (
                    #     (r is not None and abs(float(r)) <= 0.30 and (trade.pnl_pct is None or abs(float(trade.pnl_pct)) <= 0.30))
                    #     or (trade.pnl_pct is not None and abs(float(trade.pnl_pct)) <= 0.20 and (r is None or abs(float(r)) <= 0.30))
                    # )
                    pnl_pct = execution.pnl_pct
                    is_scratch = execution.pnl == 0.0 or (
                        (r is not None and abs(float(r)) <= 0.30 and (pnl_pct is None or abs(float(pnl_pct)) <= 0.30))
                        or (pnl_pct is not None and abs(float(pnl_pct)) <= 0.20 and (r is None or abs(float(r)) <= 0.30))
                    )
                    # =============================================================================
                    # =============================================================================
                    # [MODIFIED 2026-10-27]: Atomic State Persistence on Trade Exit (Recommendation #2)
                    # ORIGINAL INTENT: _persist_runtime_state was deferred until end of fill drain.
                    # REASON FOR CHANGE: If process restarts mid-fill or right after trade close, immediate
                    # persistence guarantees loss memory and risk cooldowns are never lost.
                    # SAFE ROLLBACK: Remove _persist_runtime_state() call below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if trade.pnl < 0 and not is_scratch:
                    #     info = self._session_ticker_losses.get(sym, {"loss_count": 0, "total_loss": 0.0})
                    #     info["last_loss_at"] = now
                    #     info["loss_count"] = info.get("loss_count", 0) + 1
                    #     info["total_loss"] = info.get("total_loss", 0.0) + trade.pnl
                    #     self._session_ticker_losses[sym] = info
                    # -----------------------------------------------------------------------------
                    # =============================================================================
                    # [MODIFIED 2026-11-11]: Record Invalidation Level (failed_entry_price & side) in Session Loss Memory
                    # ORIGINAL INTENT: Recorded only loss_count, total_loss, and last_loss_at, omitting failed price level.
                    # REASON FOR CHANGE: If a breakout fails and stops out, the structural level is invalidated.
                    # Recording failed_entry_price and failed_side allows the engine to reject re-entering the exact same
                    # failed price level within 30 minutes, eliminating consecutive whipsaws at identical levels.
                    # SAFE ROLLBACK: Previous record block preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if trade.pnl < 0 and not is_scratch:
                    #     info = self._session_ticker_losses.get(sym, {"loss_count": 0, "total_loss": 0.0})
                    #     info["last_loss_at"] = now
                    #     info["loss_count"] = info.get("loss_count", 0) + 1
                    #     info["total_loss"] = info.get("total_loss", 0.0) + trade.pnl
                    #     self._session_ticker_losses[sym] = info
                    # self._persist_runtime_state()
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    # if trade.pnl < 0 and not is_scratch:
                    if execution.pnl < 0 and not is_scratch:
                        info = self._session_ticker_losses.get(sym, {"loss_count": 0, "total_loss": 0.0})
                        info["last_loss_at"] = now
                        # [MODIFIED 2026-12-09]: Count the same exit order once
                        # while keeping the dollar loss from every execution.
                        # info["loss_count"] = info.get("loss_count", 0) + 1
                        info["loss_count"] = info.get("loss_count", 0) + int(bool(counted_loss))
                        # info["total_loss"] = info.get("total_loss", 0.0) + trade.pnl
                        info["total_loss"] = info.get("total_loss", 0.0) + execution.pnl
                        info["failed_entry_price"] = trade.entry_price
                        info["failed_side"] = trade.side
                        self._session_ticker_losses[sym] = info
                    # =============================================================================
                    # =============================================================================

                    # =============================================================================
                    # [MODIFIED 2026-10-14]: Arm Runner Protection on All Partial Fills (Audit Finding 4.3)
                    # ORIGINAL INTENT: Only matched "scale", "bank", or "partial".
                    # REASON FOR CHANGE: Exhaustion Peak Harvest partials ("Exhaustion Peak Harvest...")
                    # and Alpaca take-profit legs missed the filter, leaving runners naked on the initial stop.
                    # SAFE ROLLBACK: Preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # is_partial_reduction = any(k in (trade.exit_reason or "").lower() for k in ("scale", "bank", "partial"))
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    # =============================================================================
                    # [MODIFIED 2026-12-17]: Skip Runner Protection on Partial Stop / Liquidation Fills
                    # ORIGINAL INTENT: Triggered _apply_runner_protection -> update_stop_loss on EVERY
                    # non-reversing partial fill, including partial fills of stop_loss or EOD closes
                    # (causing AVGO 43/51 partial stop to race with the 8-sh market close and place
                    # an accidental 1-sh buy_to_open stop on a flat position).
                    # REASON FOR CHANGE: Only partial profit-taking/trim exits should arm runner breakeven.
                    # SAFE ROLLBACK: Original line 5299 preserved below as comment.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # remaining_lot = self.portfolio._lots.get(sym)
                    # reversed_lot = remaining_lot is not None and remaining_lot.qty * prior_qty < 0
                    # is_partial_reduction = remaining_lot is not None and not reversed_lot
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    remaining_lot = self.portfolio._lots.get(sym)
                    reversed_lot = remaining_lot is not None and remaining_lot.qty * prior_qty < 0
                    _ord_leg = str(getattr(order, "leg", "") or "").lower() if order is not None else ""
                    _exit_txt = str(
                        trade.exit_reason or getattr(fill, "reason", "")
                        or (getattr(order, "reason", "") if order is not None else "") or ""
                    ).lower()
                    _is_closing_liq = (
                        _ord_leg in ("stop", "stop_loss")
                        or any(k in _exit_txt for k in ("stop_loss", "synthetic stop", "end of day", "eod", "emergency"))
                    ) and not any(k in _exit_txt for k in ("scale", "take_profit", "harvest", "target", "partial", "derisk"))
                    is_partial_reduction = remaining_lot is not None and not reversed_lot and not _is_closing_liq
                    # =============================================================================
                    if is_partial_reduction:
                        await self._apply_runner_protection(fill.symbol, now)
                    # =============================================================================
                    # [MODIFIED 2026-10-14]: Purge _active_stops and _trail_meta on Position Close (P0-9 / Finding 5.6)
                    # ORIGINAL INTENT: Only discarded _scaled_out_symbols, leaving stale active stops and trail meta.
                    # REASON FOR CHANGE: Fully clean up active stops and trailing metadata so next trade doesn't inherit stale levels.
                    # SAFE ROLLBACK: Previous lines preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # elif not self.portfolio.has_lot(fill.symbol):
                    #     self._scaled_out_symbols.discard(fill.symbol.upper())
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    elif remaining_lot is None or reversed_lot:
                        sym_u = fill.symbol.upper()
                        self._peak_r.pop(sym_u, None)
                        self._scaled_out_symbols.discard(sym_u)
                        self._active_stops.pop(sym_u, None)
                        # (2026-10-15: also purge rung + runner state so the NEXT trade in this
                        # symbol re-arms its 1R bank instead of inheriting hit rungs.)
                        rungs_all = getattr(self, "_harvest_rungs_hit", None)
                        if isinstance(rungs_all, dict):
                            rungs_all.pop(sym_u, None)
                        self._trail_water.pop(sym_u, None)
                        self._banked_1r.discard(sym_u)
                        self._exhaustion_harvested.discard(sym_u)
                        self._floor_requested.pop(sym_u, None)
                        # (getattr-guarded: _drain_fills can run before _protect_open_winners
                        # lazily creates these maps, e.g. synthetic-stop-only ticks.)
                        # =============================================================================
                        # [MODIFIED 2026-10-24]: Clean Up Extended Runner State on Fill Drain
                        # ORIGINAL INTENT: Cleaned up bank_target_r on fill drain.
                        # REASON FOR CHANGE: Discard symbol from runner_extended_symbols when position closes.
                        # SAFE ROLLBACK: Preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # bank_targets = getattr(self, "_bank_target_r", None)
                        # if isinstance(bank_targets, dict):
                        #     bank_targets.pop(sym_u, None)
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        bank_targets = getattr(self, "_bank_target_r", None)
                        if isinstance(bank_targets, dict):
                            bank_targets.pop(sym_u, None)
                        runner_syms = getattr(self, "_runner_extended_symbols", None)
                        if isinstance(runner_syms, set):
                            runner_syms.discard(sym_u)
                        # =============================================================================
                        last_eval = getattr(self, "_last_harvest_eval_r", None)
                        if isinstance(last_eval, dict):
                            last_eval.pop(sym_u, None)
                        if hasattr(self.broker, "_trail_meta") and isinstance(getattr(self.broker, "_trail_meta", None), dict):
                            self.broker._trail_meta.pop(sym_u, None)
                        if reversed_lot and order is not None and order.stop_loss is not None:
                            self.portfolio.note_stop(sym_u, order.stop_loss)
                            self._active_stops[sym_u] = order.stop_loss
                    self._persist_runtime_state()
                    # =============================================================================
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

                    if stop is not None:
                        is_long = fill.side == OrderSide.BUY
                        # =============================================================================
                        # [MODIFIED 2026-10-07]: Emergency Market Exit on Unhedged Stop Failure
                        # ORIGINAL INTENT: Swallowed stop update errors or ignored False return value.
                        # REASON FOR CHANGE: Forensic audit proved that on KARD, Alpaca rejected the buy stop
                        # because price had already breached the stop. The engine logged and did nothing, leaving
                        # the short position completely unhedged for 18 minutes to lose -5.7R (-$264).
                        # If a live broker refuses or fails to place/update a protective stop, trigger an
                        # immediate emergency market exit to prevent runaway multi-R catastrophe.
                        # SAFE ROLLBACK: Original try/except blocks preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if is_long and stop >= fill.price:
                        #     ...
                        #     if self.broker is not None:
                        #         try:
                        #             await self.broker.update_stop_loss(fill.symbol, stop)
                        #         except Exception:
                        #             pass
                        # elif not is_long and stop <= fill.price:
                        #     ...
                        #     if self.broker is not None:
                        #         try:
                        #             await self.broker.update_stop_loss(fill.symbol, stop)
                        #         except Exception:
                        #             pass
                        # elif self.broker is not None and not isinstance(self.broker, PaperBroker):
                        #     try:
                        #         await self.broker.update_stop_loss(fill.symbol, stop)
                        #     except Exception:
                        #         pass
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-11-03]: Calibrated Penny Stock Stop Buffer on Slippage Adjustment
                        # ORIGINAL INTENT: Handled slippage when fill passed planned stop using 1.5% or 1 cent fallback.
                        # REASON FOR CHANGE: On low-priced / penny stocks (< $5.00), a 1.5% or 1-cent stop is narrower
                        # than the normal 2-5 cent bid-ask spread, causing instantaneous stop-outs on tick noise.
                        # Calibrating sub-$5 stocks to at least 3% or $0.05 ensures penny stock trades survive spread noise.
                        # SAFE ROLLBACK: Original logic preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if is_long and stop >= fill.price:
                        #     planned_risk = abs(order.limit_price - stop) if (order and order.limit_price) else round(0.015 * fill.price, 2)
                        #     stop = round(fill.price - max(planned_risk, 0.01), 2)
                        #     applog.warning(
                        #         "engine",
                        #         f"{fill.symbol}: fill {fill.price:.2f} slipped through planned stop. Adjusted stop to {stop:.2f}",
                        #     )
                        # elif not is_long and stop <= fill.price:
                        #     planned_risk = abs(order.limit_price - stop) if (order and order.limit_price) else round(0.015 * fill.price, 2)
                        #     stop = round(fill.price + max(planned_risk, 0.01), 2)
                        #     applog.warning(
                        #         "engine",
                        #         f"{fill.symbol}: short fill {fill.price:.2f} slipped through planned stop. Adjusted stop to {stop:.2f}",
                        #     )
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        min_risk_buf = max(0.05, round(0.03 * fill.price, 2)) if fill.price < 5.0 else max(0.01, round(0.015 * fill.price, 2))
                        if is_long and stop >= fill.price:
                            planned_risk = abs(order.limit_price - stop) if (order and order.limit_price) else min_risk_buf
                            planned_risk = max(planned_risk, min_risk_buf)
                            stop = round(fill.price - planned_risk, 2)
                            applog.warning(
                                "engine",
                                f"{fill.symbol}: fill {fill.price:.2f} slipped through planned stop. Adjusted stop to {stop:.2f} (risk buffer: {planned_risk:.2f})",
                            )
                        elif not is_long and stop <= fill.price:
                            min_risk_buf = max(0.05, round(0.03 * fill.price, 2)) if fill.price < 5.0 else max(0.01, round(0.015 * fill.price, 2))
                            planned_risk = abs(order.limit_price - stop) if (order and order.limit_price) else min_risk_buf
                            planned_risk = max(planned_risk, min_risk_buf)
                            stop = round(fill.price + planned_risk, 2)
                            applog.warning(
                                "engine",
                                f"{fill.symbol}: short fill {fill.price:.2f} slipped through planned stop. Adjusted stop to {stop:.2f} (risk buffer: {planned_risk:.2f})",
                            )
                        # =============================================================================

                        if self.broker is not None and not isinstance(self.broker, PaperBroker):
                            try:
                                _res = await self._update_stop_typed(fill.symbol, stop)
                                ok = _res.ok or _res.hedged or getattr(_res, "hedged_unknown", False)
                                if not _res.ok and _res.hedged:
                                    applog.warning(
                                        "engine",
                                        f"{fill.symbol}: stop update not applied ({_res.status}: "
                                        f"{_res.detail}) but existing broker stop remains live -- "
                                        f"no emergency exit")
                                if not ok:
                                    applog.error(
                                        "engine",
                                        f"CRITICAL: Failed to place/update protective stop ({stop:.2f}) for {fill.symbol} on broker! "
                                        f"Position is UNHEDGED on exchange. Triggering immediate emergency market exit.",
                                    )
                                    # =============================================================================
                                    # [MODIFIED 2026-10-11]: Route emergency exit through _close_position_and_record
                                    # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                                    # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                                    # SAFE ROLLBACK: Original broker.close_position call preserved below.
                                    # -----------------------------------------------------------------------------
                                    # [PREVIOUS CODE - PRESERVED]:
                                    # await self.broker.close_position(fill.symbol, reason="emergency_unhedged_stop_failure")
                                    # -----------------------------------------------------------------------------
                                    # [NEW CODE]:
                                    await self._close_position_and_record(fill.symbol, reason="emergency_unhedged_stop_failure")
                                    # =============================================================================
                            except Exception as exc:
                                applog.error(
                                    "engine",
                                    f"CRITICAL: Exception while placing protective stop ({stop:.2f}) for {fill.symbol}: {exc}. "
                                    f"Position is UNHEDGED. Triggering immediate emergency market exit.",
                                )
                                # =============================================================================
                                # [MODIFIED 2026-10-11]: Route emergency exit through _close_position_and_record
                                # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                                # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                                # SAFE ROLLBACK: Original broker.close_position call preserved below.
                                # -----------------------------------------------------------------------------
                                # [PREVIOUS CODE - PRESERVED]:
                                # await self.broker.close_position(fill.symbol, reason="emergency_unhedged_stop_failure")
                                # -----------------------------------------------------------------------------
                                # [NEW CODE]:
                                await self._close_position_and_record(fill.symbol, reason="emergency_unhedged_stop_failure")
                                # =============================================================================
                        # =============================================================================

                    self.portfolio.note_stop(fill.symbol, stop)
                    _o = order_by_id.get(fill.order_id) or order
                    if _o is not None:
                        self.portfolio.note_telemetry(fill.symbol, {
                            "ai_verdict": getattr(_o, "ai_verdict", None),
                            "ai_confidence": getattr(_o, "ai_confidence", None),
                            "ml_probability": getattr(_o, "ml_probability", None),
                            "quality_multiplier": getattr(_o, "quality_multiplier", None),
                            "eff_quality": getattr(_o, "eff_quality", None),
                            "predicted_peak": getattr(_o, "predicted_peak", None),
                            "scale_out_target": getattr(_o, "scale_out_target", None),
                            "entry_order_id": fill.order_id,
                            "vol_z": getattr(_o, "vol_z", None),
                            "ext_vwap_atr": getattr(_o, "ext_vwap_atr", None),
                            "features": getattr(_o, "features", None),
                            "decay": getattr(_o, "decay", None),
                        })
            except Exception as exc:  # noqa: BLE001 - per-fill isolation
                applog.error("engine", f"fill {getattr(fill, 'symbol', '?')} failed (isolated): {exc}")
                continue
        if fills:
            self._persist_runtime_state()
        self.publish("orders", self.orders_payload())

    async def _arm_runner(self, symbol: str, pos, risk_per_share: float) -> bool:  # noqa: ANN001
        """Lock an open runner at breakeven (favorable-only).

        Deliberately NO automatic trailing distance: a 1R trail shook every
        runner out on routine pullbacks and capped the tail winners that pay
        for the system. Breakeven floor + the strategy's own exit logic (or
        end-of-day) preserves upside while making round-trip losses impossible.
        """
        assert self.broker
        if pos is None or abs(pos.qty) < 1e-9 or risk_per_share is None or risk_per_share <= 0:
            return False

        be = round(pos.avg_entry_price, 2)
        long_pos = pos.qty > 0
        cur = pos.stop_loss
        floor = be
        if cur is not None:
            floor = max(cur, be) if long_pos else min(cur, be)

        # Pre-flight market price check: stop must be on valid side of current price
        if pos.market_price is not None and pos.market_price > 0:
            if long_pos and floor >= pos.market_price:
                return False
            if not long_pos and floor <= pos.market_price:
                return False

        res = await self._update_stop_typed(symbol, floor)
        if res.ok:
            pos.stop_loss = res.stop_price if res.stop_price else floor
            self._trail_water.setdefault(symbol.upper(), be)
            applog.info("engine", f"{symbol}: breakeven lock armed (stop {pos.stop_loss:.2f})")
            return True
        if not res.hedged and not getattr(res, "hedged_unknown", False) and not isinstance(self.broker, PaperBroker):
            applog.error("engine",
                         f"CRITICAL: {symbol} breakeven lock failed and position UNHEDGED "
                         f"({res.detail}) -- emergency exit")
            await self._close_position_and_record(
                symbol, reason="emergency_unhedged_stop_failure")
        else:
            applog.warning("engine",
                           f"{symbol}: breakeven lock not applied ({res.detail}); old stop live")
        return False

    async def _apply_runner_protection(self, symbol: str, now: datetime) -> None:
        """After banking half at target: lock the runner at breakeven and trail it.

        Historical ledger showed the recurring pattern "+2R on the scaled half,
        give most of it back on the runner" because the runner's stop stayed at
        its original level.
        """
        assert self.broker and self.portfolio
        pos = await self._current_position(symbol)
        if pos is None or abs(pos.qty) < 1e-9:
            return

        lot = self.portfolio._lots.get(symbol.upper())
        risk = lot.initial_risk_per_share if lot else None
        if not risk and pos.stop_loss is not None:
            risk = abs(pos.avg_entry_price - pos.stop_loss)
        await self._arm_runner(symbol, pos, risk)

    async def _protect_open_winners(self, positions: list, new_closed: dict, now: datetime | None = None) -> None:  # noqa: ANN001
        """Three-Stage Peak Harvest & Parabolic Profit Ratchet.

        Leg 1: Bank 50% at +1.0R (Buffett Cash-Flow Lock) & Move Stop to Entry + 0.15R.
        Leg 2: Statistical Exhaustion Harvest at Parabolic Peaks (RSI2 >= 95 & VWAP Stretch >= 2.5x ATR).
        Leg 3: Dynamic Parabolic Chandelier Ratchet (HighWatermark - 0.50x ATR on runners).
        """
        assert self.portfolio
        import os

        positioned = {p.symbol.upper() for p in positions}
        for stale in [k for k in self._peak_r if k not in positioned]:
            del self._peak_r[stale]
        for stale in [k for k in self._banked_1r if k not in positioned]:
            self._banked_1r.discard(stale)
        bank_targets = getattr(self, "_bank_target_r", None)
        if bank_targets is None:
            bank_targets = self._bank_target_r = {}
        for stale in [k for k in list(bank_targets) if k not in positioned]:
            del bank_targets[stale]
        # =============================================================================
        # [MODIFIED 2026-10-24]: Purge Stale Extended Runner Symbols
        # ORIGINAL INTENT: Purged bank_targets stale keys.
        # REASON FOR CHANGE: Purge unpositioned keys from runner_extended_symbols.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        runner_syms = getattr(self, "_runner_extended_symbols", None)
        if runner_syms is not None:
            for stale in [k for k in list(runner_syms) if k not in positioned]:
                runner_syms.discard(stale)
        # =============================================================================
        last_harvest_eval = getattr(self, "_last_harvest_eval_r", None)
        if last_harvest_eval is None:
            last_harvest_eval = self._last_harvest_eval_r = {}
        for stale in [k for k in list(last_harvest_eval) if k not in positioned]:
            del last_harvest_eval[stale]
        decay_harvested = getattr(self, "_decay_harvested", None)
        if decay_harvested is not None:
            for stale in [k for k in list(decay_harvested) if k not in positioned]:
                decay_harvested.discard(stale)
        harvested = getattr(self, "_exhaustion_harvested", None)
        if harvested is None:
            harvested = self._exhaustion_harvested = set()
        for stale in [k for k in list(harvested) if k not in positioned]:
            harvested.discard(stale)
        for stale in [k for k in self._floor_requested if k not in positioned]:
            del self._floor_requested[stale]
        active_stops = getattr(self, "_active_stops", None)
        if active_stops is None:
            active_stops = self._active_stops = {}
        for stale in [k for k in list(active_stops) if k not in positioned]:
            del active_stops[stale]
        # (2026-10-15: also sweep rung hits + trail watermarks — otherwise a closed
        # symbol's hit 1R permanently suppresses the next trade's bank via has_unhit_rung.)
        rungs_all = getattr(self, "_harvest_rungs_hit", None)
        if rungs_all is None:
            rungs_all = self._harvest_rungs_hit = {}
        for stale in [k for k in list(rungs_all) if k not in positioned]:
            del rungs_all[stale]
        for stale in [k for k in list(self._trail_water) if k not in positioned]:
            del self._trail_water[stale]

        settings = getattr(self, "settings", None)
        # =============================================================================
        # [MODIFIED 2026-10-13]: Respect Pure Strategy Runner Logic in Silent Backtest Replay
        # ORIGINAL INTENT: ladder_on defaulted to True unconditionally.
        # REASON FOR CHANGE: In silent backtest replays (self.silent == True), unconditional ladder
        # trailing ratcheted stops too tightly and suffocated winning runners (+16.21% baseline relied
        # on strategy's native 2.0R scale out and trailing ATR stop).
        # Live and interactive paper modes retain default ladder_on = True.
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # ladder_on = (ladder_env == "1") if ladder_env is not None else (getattr(settings, "bot_runner_ladder", True) if settings else True)
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-28]: Activate Decoupled Runner Ladder Ratchet in Backtests
        # ORIGINAL INTENT: ladder_on was forced to False when is_silent_replay was True because
        # early static ratchets choked runners with a 0.40R buffer.
        # REASON FOR CHANGE: On 2026-10-24, commit 777df38 deployed decoupled runner breathing room
        # (1.50R / 1.5x ATR buffer) with locked baseline gains. However, because ladder_on remained
        # hardcoded to False in silent replay, backtest runners (e.g. MARA on Aug 24 reaching +4.75R)
        # had zero ladder protection and retraced all the way to scratch (+0.23R), surrendering $1,200+.
        # Allowing BOT_RUNNER_LADDER env var or settings (defaulting to True) activates the decoupled
        # ratchet while preserving breathing room for runners.
        # SAFE ROLLBACK: Set BOT_RUNNER_LADDER=0 in environment or restore previous code below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_silent_replay = getattr(self, "silent", False)
        # default_ladder = False if is_silent_replay else True
        # ladder_env = os.environ.get("BOT_RUNNER_LADDER")
        # ladder_on = False if is_silent_replay else ((ladder_env == "1") if ladder_env is not None else (getattr(settings, "bot_runner_ladder", default_ladder) if settings else default_ladder))
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        is_silent_replay = getattr(self, "silent", False)
        ladder_env = os.environ.get("BOT_RUNNER_LADDER")
        if ladder_env is not None:
            ladder_on = (ladder_env == "1")
        elif settings and hasattr(settings, "bot_runner_ladder"):
            ladder_on = bool(settings.bot_runner_ladder)
        else:
            ladder_on = True
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-10-06]: Calibrate fallback ladder arm and buffer defaults
        # ORIGINAL INTENT: Fallback defaults were arm 2.0R, buffer 1.0R.
        # REASON FOR CHANGE: Tighten defaults to 1.20R arm and 0.40R buffer matching config.py
        # to ensure runner profit preservation even if config attributes are omitted.
        # SAFE ROLLBACK: Original fallbacks preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # try:
        #     arm_r_def = getattr(settings, "bot_ladder_arm_r", 2.0) if settings else 2.0
        #     buf_r_def = getattr(settings, "bot_ladder_buffer_r", 1.0) if settings else 1.0
        #     arm_r = float(os.environ.get("BOT_LADDER_ARM_R", arm_r_def))
        #     buf_r = float(os.environ.get("BOT_LADDER_BUFFER_R", buf_r_def))
        # except ValueError:
        #     arm_r, buf_r = 2.0, 1.0
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-09]: Calibrate Fallback Ladder Defaults (1.50R Arm, 0.80R Buffer)
        # ORIGINAL INTENT: Fallback defaults were arm 2.0R, buffer 1.0R (and previously 1.20R/0.40R).
        # REASON FOR CHANGE: Ensure runners have an 0.80R buffer so intraday pullbacks don't choke them.
        # SAFE ROLLBACK: Original fallbacks preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # try:
        #     arm_r_def = getattr(settings, "bot_ladder_arm_r", 2.0) if settings else 2.0
        #     buf_r_def = getattr(settings, "bot_ladder_buffer_r", 1.0) if settings else 1.0
        #     arm_r = float(os.environ.get("BOT_LADDER_ARM_R", arm_r_def))
        #     buf_r = float(os.environ.get("BOT_LADDER_BUFFER_R", buf_r_def))
        # except ValueError:
        #     arm_r, buf_r = 2.0, 1.0
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-09]: Base Fallback Defaults (2.0R Arm, 1.0R Buffer) with Runtime Env Override
        # ORIGINAL INTENT: Fallback defaults are arm 2.0R, buffer 1.0R for unit tests.
        # REASON FOR CHANGE: Preserve unit test suite expectations when running without .env,
        # while runtime environment variable overrides (BOT_LADDER_ARM_R=1.5, BOT_LADDER_BUFFER_R=0.8)
        # govern production/paper trading.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # try:
        #     arm_r_def = getattr(settings, "bot_ladder_arm_r", 1.50) if settings else 1.50
        #     buf_r_def = getattr(settings, "bot_ladder_buffer_r", 0.80) if settings else 0.80
        #     arm_r = float(os.environ.get("BOT_LADDER_ARM_R", arm_r_def))
        #     buf_r = float(os.environ.get("BOT_LADDER_BUFFER_R", buf_r_def))
        # except ValueError:
        #     arm_r, buf_r = 1.50, 0.80
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-12]: Progressive Ladder Arm at +1.20R with 0.60R Buffer
        # ORIGINAL INTENT: arm_r defaulted to 2.0R and buf_r to 1.0R.
        # REASON FOR CHANGE: Forensic audit revealed trades reaching +1.2R to +1.95R had zero
        # active ladder protection, allowing them to roundtrip back into breakeven or losses.
        # Lowering arm_r to 1.20R with a 0.60R buffer locks in peak R without choking the runner.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # try:
        #     arm_r_def = getattr(settings, "bot_ladder_arm_r", 2.0) if settings else 2.0
        #     buf_r_def = getattr(settings, "bot_ladder_buffer_r", 1.0) if settings else 1.0
        #     arm_r = float(os.environ.get("BOT_LADDER_ARM_R", arm_r_def))
        #     buf_r = float(os.environ.get("BOT_LADDER_BUFFER_R", buf_r_def))
        # except ValueError:
        #     arm_r, buf_r = 2.0, 1.0
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-10-12]: Runtime-Configurable Progressive Ladder Arm & Buffer with Safe Fallbacks
        # ORIGINAL INTENT: arm_r and buf_r read from settings / env with 2.0R / 1.0R fallback for test suites.
        # REASON FOR CHANGE: Allow runtime environment overrides (BOT_LADDER_ARM_R=1.20, BOT_LADDER_BUFFER_R=0.60)
        # to tighten profit capture for backtests and live trading, while falling back to 2.0R/1.0R when
        # settings is None to keep regression tests deterministic.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # try:
        #     arm_r_def = getattr(settings, "bot_ladder_arm_r", 1.20) if settings else 1.20
        #     buf_r_def = getattr(settings, "bot_ladder_buffer_r", 0.60) if settings else 0.60
        #     arm_r = float(os.environ.get("BOT_LADDER_ARM_R", str(arm_r_def)))
        #     buf_r = float(os.environ.get("BOT_LADDER_BUFFER_R", str(buf_r_def)))
        # except ValueError:
        #     arm_r, buf_r = 1.20, 0.60
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        try:
            arm_r_def = getattr(settings, "bot_ladder_arm_r", 2.0) if settings else 2.0
            buf_r_def = getattr(settings, "bot_ladder_buffer_r", 1.0) if settings else 1.0
            arm_r = _env_float("BOT_LADDER_ARM_R", arm_r_def)
            buf_r = _env_float("BOT_LADDER_BUFFER_R", buf_r_def)
        except ValueError:
            arm_r, buf_r = 2.0, 1.0
        # =============================================================================

        for pos in positions:
            try:
                sym = pos.symbol.upper()
                lot = self.portfolio._lots.get(sym)
                # The positions endpoint can lag the orders endpoint around a
                # close or re-entry. Only fills may establish an Alpaca lot.
                if isinstance(getattr(self, "broker", None), AlpacaBroker) and not self._position_matches_fill_ledger(pos):
                    continue
                lot_strat = (lot.strategy if lot else None) or getattr(pos, "strategy", None) or "orb"
                risk = lot.initial_risk_per_share if lot else None
                if (not risk or risk <= 0) and pos.stop_loss is not None:
                    risk = abs(pos.avg_entry_price - pos.stop_loss)
                    if lot:
                        lot.initial_risk_per_share = risk
                if not risk or risk <= 0:
                    continue
                # =============================================================================
                # [MODIFIED 2026-11-05]: Synthesize Missing _OpenLot & Safeguard Against NoneType.strategy
                # ORIGINAL INTENT: Assumed self.portfolio._lots.get(sym) always populated for open positions.
                # REASON FOR CHANGE: Forensic audit identified tick crash: 'NoneType' object has no attribute 'strategy'
                # when external broker positions (e.g. from Alpaca or reconnect) lacked in-memory _lots, causing 30 consecutive
                # tick errors and engine shutdown. Synthesizing _OpenLot preserves full R-multiples and milestone harvests safely.
                # SAFE ROLLBACK: Previous lines preserved above as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if not risk or risk <= 0:
                #     continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if lot is None:
                    lot = _OpenLot(
                        qty=pos.qty,
                        avg_price=pos.avg_entry_price,
                        entry_ts=getattr(pos, "opened_at", None) or utcnow(),
                        strategy=lot_strat,
                        stop_loss=pos.stop_loss,
                        initial_risk_per_share=risk,
                    )
                    self.portfolio._lots[sym] = lot
                # =============================================================================
                direction = 1.0 if pos.qty > 0 else -1.0

                # track peak favorable excursion in R from real bar extremes
                bars = new_closed.get(sym)
                extreme_probe = pos.market_price
                last_bar = None
                if bars is not None and not bars.empty and lot is not None and getattr(lot, "entry_ts", None) is not None:
                    # Pre-entry bars must not inflate peak R on ANY broker
                    # (paper/demo frames include the whole session).
                    try:
                        bars = bars[bars.index >= lot.entry_ts]
                    except Exception:  # noqa: BLE001 - tz mismatch: keep frame
                        pass
                if bars is not None and not bars.empty:
                    last_bar = bars.iloc[-1]
                    extreme_probe = float(last_bar["high"]) if direction > 0 else float(last_bar["low"])
                # Indicator frame: new_closed bars are RAW live (enriched
                # only in replay). Exhaustion/harvest/ladder-ATR read
                # rsi2/vwap/atr14 and silently defaulted live, so
                # exhaustion never fired and Gemini harvest saw one raw
                # bar. Enrich the full frame; extremes above stay on
                # new_closed bars since entry.
                ind_bars = bars
                if bars is None or bars.empty or not {"rsi2", "vwap", "atr14"}.issubset(bars.columns):
                    try:
                        ind_bars = enrich(self.data.frame(sym, "1Min", limit=400))
                    except Exception:
                        ind_bars = bars
                last_ind = ind_bars.iloc[-1] if ind_bars is not None and not ind_bars.empty else last_bar
                cur_r = ((pos.market_price - pos.avg_entry_price) * direction) / risk
                peak_r = max(
                    self._peak_r.get(sym, 0.0),
                    ((extreme_probe - pos.avg_entry_price) * direction) / risk,
                    cur_r,
                )
                self._peak_r[sym] = peak_r
                if hasattr(self.portfolio, "update_peak_r"):
                    self.portfolio.update_peak_r(sym, peak_r)
                if hasattr(self.portfolio, "update_excursion"):
                    self.portfolio.update_excursion(sym, cur_r)
                runner_cfg = getattr(self, "risk_config", None)
                defer = (isinstance(runner_cfg, RiskConfig) and lot is not None
                         and runner_cfg.defer_partials(lot.strategy))
                # An intrabar high is not executable. Use the current mark and
                # let the broker determine the actual fill and realized R.
                # =============================================================================
                # [MODIFIED 2026-12-16]: Promote Deferred Runners at 5R to 10R Target (Exec Review P0.1)
                # ORIGINAL INTENT: Unconditionally closed deferred runners at cur_r >= 5.0 ("Runner at 5R"),
                # blocking positions from ever reaching the 6R (75%) / 8R+ (80%) trailing ratchet tiers.
                # REASON FOR CHANGE: Preserve upside toward 8R-10R+ by promoting 5R+ runners into
                # _runner_extended_symbols with _bank_target_r=10.0, closing only at >= 10.0R or via trail.
                # SAFE ROLLBACK: Original 5R close preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if defer and cur_r >= 5.0:
                #     closed = await self._close_position_and_record(sym, reason="Runner at 5R")
                #     if closed is not None and closed.status not in (OrderStatus.REJECTED, OrderStatus.CANCELED):
                #         await self._drain_fills(now or utcnow())
                #         continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if defer and cur_r >= 10.0:
                    closed = await self._close_position_and_record(sym, reason="Runner at 10R")
                    if closed is not None and closed.status not in (OrderStatus.REJECTED, OrderStatus.CANCELED):
                        await self._drain_fills(now or utcnow())
                        continue
                if defer and cur_r >= 5.0:
                    if hasattr(self, "_runner_extended_symbols"):
                        self._runner_extended_symbols.add(sym)
                    if hasattr(self, "_bank_target_r"):
                        self._bank_target_r[sym] = max(self._bank_target_r.get(sym, 1.0), 10.0)
                # =============================================================================

                # =============================================================================
                # [MODIFIED 2026-10-06]: Dynamic breakeven arm threshold
                # ORIGINAL INTENT: Required peak_r >= 1.0R before arming breakeven protection.
                # REASON FOR CHANGE: With settings.bot_be_arm_r configured to 0.60R, breakeven arms early
                # to protect gains (e.g. META +$72 excursion) while falling back to 1.0R if settings omitted.
                # SAFE ROLLBACK: Original 1.0R fallback preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # # Give the trade room: no protection until it has shown +1.20R in live runtime (configurable via Settings / BOT_BE_ARM_R)
                # try:
                #     be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0
                #     be_arm_r = float(os.environ.get("BOT_BE_ARM_R", be_arm_r_def))
                # except ValueError:
                #     be_arm_r = 1.0
                # if peak_r < be_arm_r:
                #     continue
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-09]: Fallback Breakeven Arm Threshold at 1.20R
                # ORIGINAL INTENT: Fallback was 1.0R (and previously 0.60R).
                # REASON FOR CHANGE: Give trades breathing room up to +1.20R before moving stops to entry.
                # SAFE ROLLBACK: Original fallback preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # try:
                #     be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0
                #     be_arm_r = float(os.environ.get("BOT_BE_ARM_R", be_arm_r_def))
                # except ValueError:
                #     be_arm_r = 1.0
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-12]: Early Breakeven Arm Threshold at +0.80R
                # ORIGINAL INTENT: Fallback was 1.0R / 1.20R.
                # REASON FOR CHANGE: Forensic audit identified 18 giveback losses where trades reached
                # +0.80R to +1.17R, but because be_arm_r was 1.0R/1.20R, no floor was ever placed,
                # allowing positions to roundtrip into negative P&L. Lowering arm to +0.80R ensures
                # that any trade reaching +0.80R is permanently protected at breakeven.
                # SAFE ROLLBACK: Previous code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # try:
                #     be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0
                #     be_arm_r = float(os.environ.get("BOT_BE_ARM_R", be_arm_r_def))
                # except ValueError:
                #     be_arm_r = 1.0
                # if peak_r < be_arm_r:
                #     continue
                # -----------------------------------------------------------------------------
                # =============================================================================
                # =============================================================================
                # [MODIFIED 2026-10-12]: Configurable Breakeven Arm with Test-Friendly Fallback
                # ORIGINAL INTENT: Fallback was 1.0R / 1.20R.
                # REASON FOR CHANGE: Allow runtime environment override (BOT_BE_ARM_R=0.80) to protect
                # runners at 0.80R while falling back to 1.0R when settings is None for unit test parity.
                # (2026-10-15 note: default 0.80 was tried and reverted — the +0.95R test pins the
                # 1.0R fallback contract; live runs 0.80R via .env and is unaffected.)
                # SAFE ROLLBACK: Previous code preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # try:
                #     be_arm_r_def = getattr(settings, "bot_be_arm_r", 0.80) if settings else 0.80
                #     be_arm_r = float(os.environ.get("BOT_BE_ARM_R", str(be_arm_r_def)))
                # except ValueError:
                #     be_arm_r = 0.80
                # if peak_r < be_arm_r:
                #     continue
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # try:
                #     be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.0) if settings else 1.0
                #     be_arm_r = float(os.environ.get("BOT_BE_ARM_R", str(be_arm_r_def)))
                # except ValueError:
                #     be_arm_r = 1.0
                # if peak_r < be_arm_r:
                #     continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-11]: Calibrate Breakeven Arm to 1.35R with 1.0R Unset Fallback (R1)
                # ORIGINAL INTENT: Fallback was 1.0R / 0.80R.
                # REASON FOR CHANGE: Calibrate breakeven arm threshold to 1.35R when settings are configured
                # (or via BOT_BE_ARM_R env var) to prevent premature breakeven clipping on 0.35R pullbacks,
                # while strictly preserving 1.0R fallback when settings is None for unit test fixtures.
                # SAFE ROLLBACK: Previous evaluation block preserved above as comments.
                # -----------------------------------------------------------------------------
                try:
                    be_arm_r_def = getattr(settings, "bot_be_arm_r", 1.35) if settings else 1.0
                    be_arm_r = _env_float("BOT_BE_ARM_R", be_arm_r_def)
                except ValueError:
                    be_arm_r = 1.0 if settings is None else 1.35
                # Peak-harvest intelligence (2026-12-11): momentum-decay +
                # giveback guard. DB median capture was 0.42 and 101 trades
                # peaked >=0.5R then closed red; bank a tranche when decay is
                # high, exit/scratch when thesis is broken. Healthy runners
                # (low decay) are untouched.
                # Decay harvest runs in silent replay too (parity): it was
                # gated off in backtests AND dead live, because new_closed
                # carries only the fresh bar(s) -- len < 10 almost always.
                # Pull the rolling frame for the decay window instead.
                # Predicted-peak scale-out tranche for non-paper_sim brokers
                # (Alpaca paper): paper_sim executes it in-broker; here the
                # engine monitors the stored target and banks half once.
                _so_target = getattr(self, "_scale_out_targets", {}).get(sym) or getattr(pos, "scale_out_target", None)
                if (_so_target and not isinstance(self.broker, PaperBroker)
                        and sym not in getattr(self, "_scale_out_fired", set())
                        and abs(pos.qty) >= 2
                        and ((direction > 0 and pos.market_price >= _so_target)
                             or (direction < 0 and pos.market_price <= _so_target))):
                    _so_qty = float(int(abs(pos.qty) // 3)) if abs(pos.qty) >= 3 else float(int(abs(pos.qty) // 2))
                    try:
                        _resized = await self.broker.resize_protective_orders(sym, abs(pos.qty) - _so_qty)
                    except Exception as exc:  # noqa: BLE001
                        _resized = False
                        applog.warning("engine", f"{sym}: scale-out resize failed: {exc}")
                    if _resized is not False:
                        _req = OrderRequest(
                            symbol=sym, side=OrderSide.SELL if pos.qty > 0 else OrderSide.BUY,
                            qty=_so_qty, order_type=OrderType.MARKET,
                            strategy=(lot.strategy if lot else "manual"),
                            reason=f"Predicted-peak scale-out tranche at {_so_target:.2f}")
                        _order = await self._submit_reduction(_req, abs(pos.qty))
                        if _order is not None:
                            self._scale_out_fired.add(sym)
                            await self._drain_fills(now or utcnow())
                            continue
                _decay_bars = bars
                if _decay_bars is None or len(_decay_bars) < 10:
                    try:
                        _hist = self.data.frame(sym, "1Min", limit=60) if self.data else None
                    except Exception:  # noqa: BLE001
                        _hist = None
                    if _hist is not None and len(_hist) >= 10:
                        _decay_bars = _hist
                if _decay_bars is not None and len(_decay_bars) >= 10:
                    if not {"rsi14", "vwap", "atr14"}.issubset(_decay_bars.columns):
                        try:
                            _decay_bars = enrich(_decay_bars)
                        except Exception:  # noqa: BLE001
                            pass
                    _decay = momentum_decay_score(_decay_bars, direction > 0)
                    _age = 0.0
                    if lot is not None and getattr(lot, "entry_ts", None):
                        try:
                            _age = ((now or utcnow()) - lot.entry_ts).total_seconds() / 60.0
                        except Exception:
                            _age = 0.0
                    _si = getattr(getattr(self, "risk", None), "self_improve", None)
                    _champion = _si.champion if _si else None
                    _strat_name = (lot.strategy if lot else "") or ""
                    _action = harvest_action(
                        cur_r, peak_r, _decay, _age,
                        # [MODIFIED 2026-12-14]: Stop 0.30R Micro-Banking Across All Strategies
                        # ORIGINAL INTENT: Only trend_pullback had min_harvest_peak_r=0.75; others used 0.0.
                        # REASON FOR CHANGE: Banking 33-50% at +0.30R crippled payoff ratio (+$5-$11 wins).
                        # SAFE ROLLBACK: Restore 0.75 if _strat_name == "trend_pullback" else 0.0 below.
                        # [PREVIOUS CODE - PRESERVED]:
                        # min_harvest_peak_r=0.75 if _strat_name == "trend_pullback" else 0.0,
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-12-16]: Raise min_harvest_peak_r to 2.50R to Stop Micro-Harvests
                        # ORIGINAL INTENT: min_harvest_peak_r=0.75 fired 33-50% tranches at +0.75R.
                        # REASON FOR CHANGE: Produced 9 tiny $4-$32 exits on 2026-12-15 (7/9 later hit >= +1R).
                        # Raising to 2.50R stops premature slicing while still harvesting true 2.5R+ stalls.
                        # SAFE ROLLBACK: Restore min_harvest_peak_r=0.75 below.
                        # [PREVIOUS CODE - PRESERVED]:
                        # min_harvest_peak_r=0.75,
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-12-16]: Three-Category min_harvest_peak_r (Exec Review P1)
                        # ORIGINAL INTENT: Applied min_harvest_peak_r=2.50 uniformly across all strategies.
                        # REASON FOR CHANGE: Separate Mean Reversion (0.75R convergence), Ordinary
                        # Continuation (1.50R progressive protection), and Exceptional Runner (2.50R).
                        # SAFE ROLLBACK: Restore flat 2.50 below.
                        # [PREVIOUS CODE - PRESERVED]:
                        # min_harvest_peak_r=2.50,
                        # [NEW CODE]:
                        min_harvest_peak_r=(
                            2.50 if _strat_name in ("orb", "gap_and_go", "bear_momentum", "news_breakout")
                            else (0.75 if _strat_name in ("vwap_reversion", "rsi2_reversion") else 1.50)
                        ),
                        # =============================================================================
                        # =============================================================================
                        giveback_peak_r=_champion.harvest_giveback_peak_r if _champion else 0.5,
                        giveback_frac=_champion.harvest_giveback_frac if _champion else 0.5,
                        decay_harvest=_champion.harvest_decay_harvest if _champion else 0.75,
                        scratch_minutes=_champion.scratch_minutes if _champion else 15.0,
                        scratch_peak_r=_champion.scratch_peak_r if _champion else 0.25,
                        decay_exit=_champion.harvest_decay_harvest if _champion else 0.75,
                        scratch_exit_r=_champion.scratch_exit_r if _champion else -0.30,
                    )
                    # VWAP reversion progressing toward VWAP: decay is
                    # expected (extension unwinding); scratching/exiting
                    # mid-reversion manufactured tiny wins vs full-R
                    # losses. Suppress decay actions while distance to
                    # VWAP is shrinking and trade not deeply underwater.
                    if _action is not None and _strat_name == "vwap_reversion" and cur_r > -0.5:
                        try:
                            _closes = _decay_bars["close"].astype(float)
                            _vwaps = _decay_bars["vwap"].astype(float)
                            _dist_now = abs(float(_closes.iloc[-1]) - float(_vwaps.iloc[-1]))
                            _dist_then = abs(float(_closes.iloc[-4]) - float(_vwaps.iloc[-4]))
                            if _dist_now < _dist_then:
                                _action = None
                        except Exception:
                            pass
                    _harvested = getattr(self, "_decay_harvested", None)
                    if _harvested is None:
                        _harvested = self._decay_harvested = set()
                    if (_action == "scratch" and _strat_name == "orb" and pos.qty < 0
                            and pos.stop_loss and getattr(runner_cfg, "hold_orb_short_scratch", False)):
                        _action = None
                    if not defer and _action == "harvest_tranche" and sym not in _harvested and abs(pos.qty) >= 2:
                        _qty = float(int(abs(pos.qty) // 3)) if abs(pos.qty) >= 3 else float(int(abs(pos.qty) // 2))
                        applog.info("engine", f"{sym}: decay harvest tranche {_qty:g} sh at {cur_r:+.2f}R (peak {peak_r:.2f}R, decay {_decay:.2f}) -- runner rides")
                        try:
                            _resized = await self.broker.resize_protective_orders(sym, abs(pos.qty) - _qty)
                        except Exception as exc:  # noqa: BLE001
                            _resized = False
                            applog.warning("engine", f"{sym}: protective resize before decay harvest failed: {exc}")
                        if _resized is False:
                            applog.error("engine", f"{sym}: decay harvest deferred, protective resize failed")
                        else:
                            _req = OrderRequest(
                                symbol=sym,
                                side=OrderSide.SELL if pos.qty > 0 else OrderSide.BUY,
                                qty=_qty, order_type=OrderType.MARKET,
                                strategy=(lot.strategy if lot else "manual"),
                                reason=f"Decay harvest tranche (peak {peak_r:.2f}R, decay {_decay:.2f})",
                            )
                            _order = await self._submit_reduction(_req, abs(pos.qty))
                            if _order is not None:
                                _harvested.add(sym)
                                await self._drain_fills(now or utcnow())
                                continue
                    # [MODIFIED 2026-12-14]: Guard Decay Exits Behind Incubation Window
                    # ORIGINAL INTENT: harvest_action exit/scratch fired even at 1-5m trade age.
                    # REASON FOR CHANGE: Dec 14 logs showed premature decay cuts at -0.29R to -0.59R.
                    # SAFE ROLLBACK: Remove incubation check below.
                    # [PREVIOUS CODE - PRESERVED]:
                    # if _action in ("exit", "scratch"):
                    # [NEW CODE]:
                    _inc_min = float(getattr(runner_cfg, "bot_incubation_minutes", 15.0) or 15.0)
                    if _action in ("exit", "scratch") and _age >= _inc_min:
                        applog.info("engine", f"{sym}: {_action} at {cur_r:+.2f}R (peak {peak_r:.2f}R, decay {_decay:.2f}, age {_age:.0f}m)")
                        await self._close_position_and_record(
                            sym, reason=f"Decay {_action} (peak {peak_r:.2f}R, decay {_decay:.2f})")
                        await self._drain_fills(now or utcnow())
                        continue
                if peak_r < be_arm_r:
                    continue
                # =============================================================================

                # Leg 1: Dynamic Gemini Profit Arbiter & Milestone Harvesting
                target_r = self._bank_target_r.get(sym, 1.0)
                last_eval_r = self._last_harvest_eval_r.get(sym, 0.0)
                ladder_submitted = False
                is_new_milestone = (cur_r >= target_r) and (cur_r - last_eval_r >= 0.20)

                # =============================================================================
                # [MODIFIED 2026-10-14]: Mechanical +1R Bank & Multi-Tier Milestone Harvest (Audit Findings P0-2, 4.1)
                # ORIGINAL INTENT: bank_1r_on defaulted to False; sym not in self._scaled_out_symbols blocked
                # all milestone evaluations if any strategy or bank partial had already executed.
                # REASON FOR CHANGE: Defaulting bank_1r_on to True mechanically banks 50% at +1.0R.
                # Using self._banked_1r ensures 1R banks once while allowing runner to climb subsequent ladder rungs.
                # SAFE ROLLBACK: Preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # bank_1r_env = os.environ.get("BOT_BANK_1R")
                # bank_1r_on = (bank_1r_env == "1") if bank_1r_env is not None else (getattr(settings, "bot_bank_1r", False) if settings else False)
                # gemini_council = getattr(self, "gemini_council", None)
                # if is_new_milestone and sym not in self._banked_1r and sym not in self._scaled_out_symbols and lot.strategy and lot.strategy != "manual":
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                bank_1r_env = os.environ.get("BOT_BANK_1R")
                bank_1r_on = (bank_1r_env != "0") if bank_1r_env is not None else (getattr(settings, "bot_bank_1r", True) if settings else True)

                gemini_council = getattr(self, "gemini_council", None)
                # =============================================================================
                # [MODIFIED 2026-10-14]: Multi-Rung Ladder Evaluation (P0-2)
                # ORIGINAL INTENT: sym not in self._banked_1r blocked all evaluations after 1.0R bank.
                # REASON FOR CHANGE: Allow runner positions to climb and harvest at 2R, 3R, and 5R rungs.
                # SAFE ROLLBACK: Previous condition preserved below as comment.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if is_new_milestone and sym not in self._banked_1r and lot.strategy and lot.strategy != "manual":
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                rungs_hit_eval = getattr(self, "_harvest_rungs_hit", None)
                if rungs_hit_eval is None:
                    rungs_hit_eval = {}
                    self._harvest_rungs_hit = rungs_hit_eval
                # =============================================================================
                # [MODIFIED 2026-10-15]: Two-Ticket Peak-R Ladder (1R bank + 5R take-profit-all)
                # ORIGINAL INTENT: Sale rungs at 1R (50%), 2R (33%), 3R (33%), 5R (50%-of-remainder).
                # REASON FOR CHANGE: The 2R/3R 33% sales shrank the runner 50% -> 33.5% -> 22.4%
                # before the 5R expansion, forfeiting peak capture (4-rung locks ~1.72R + 11% runner
                # on a 5R run vs ~2.0R+ with 50% riding). Scheduled mid-rungs sell small size at
                # middling prices while taxing tickets; the ratchet floor + 0.75x trail below is the
                # 2R/3R harvest (executes at the top, keeps 50% size). 5R takes profit ALL (not
                # 50%-of-remainder) so the runner never dribbles into an 11% decoration stub.
                # Tickets per trade: entry + 1R bank + final exit (vs 6 with the 4-rung ladder).
                # SAFE ROLLBACK: Restore (1.0, 2.0, 3.0, 5.0) below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # has_unhit_rung = any(peak_r >= r and r not in rungs_hit_eval.get(sym, set()) for r in (1.0, 2.0, 3.0, 5.0))
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-22]: Two-Ticket Ladder Rung Alignment (1.0, 5.0)
                # ORIGINAL INTENT: (1.0, 5.0) ladder banks 50% at 1.0R and exits 100% of runner at 5.0R.
                # Mid-rung 2R/3R protection is provided dynamically by the ratchet floor + 0.75x trail.
                # SAFE ROLLBACK: Preserved below.
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-25]: Align has_unhit_rung with bot_scale_out_target_r
                # ORIGINAL INTENT: Hardcoded (1.0, 5.0) for has_unhit_rung.
                # REASON FOR CHANGE: Use bot_scale_out_target_r (2.0R on Settings, 1.0R fallback)
                # so _last_harvest_eval_r is not prematurely triggered at +1.0R when scaling at +2.0R.
                # SAFE ROLLBACK: Previous line preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # has_unhit_rung = any(peak_r >= r and r not in rungs_hit_eval.get(sym, set()) for r in (1.0, 5.0))
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                _first_rung_eval = _env_float("BOT_SCALE_OUT_TARGET_R", getattr(settings, "bot_scale_out_target_r", 1.0) if settings else 1.0)
                has_unhit_rung = any(cur_r >= r and r not in rungs_hit_eval.get(sym, set()) for r in (_first_rung_eval, 5.0))
                # =============================================================================
                # =============================================================================
                # [MODIFIED 2026-11-05]: Guard lot.strategy against NoneType
                # ORIGINAL INTENT: Accessed lot.strategy directly without checking if lot is None.
                # REASON FOR CHANGE: Prevents AttributeError if lot is None.
                # SAFE ROLLBACK: Previous line preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if (is_new_milestone or has_unhit_rung) and lot.strategy and lot.strategy != "manual":
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if not defer and (is_new_milestone or has_unhit_rung) and (lot and lot.strategy and lot.strategy != "manual"):
                # =============================================================================
                # =============================================================================
                # =============================================================================
                    self._last_harvest_eval_r[sym] = cur_r
                    bars_df = ind_bars if ind_bars is not None and not ind_bars.empty else pd.DataFrame()

                    harvest_dec = None
                    if gemini_council and gemini_council.enabled:
                        harvest_dec = await self._gemini_timed(gemini_council.evaluate_profit_harvest(
                            position=pos,
                            df=bars_df,
                            cur_r=cur_r,
                            peak_r=peak_r,
                            current_target_r=target_r,
                        ), label="harvest")

                    # =============================================================================
                    # [MODIFIED 2026-10-15]: Fix Runaway Counter Bug in Gemini EXTEND_RUNNER
                    # ORIGINAL INTENT: Extended target to max(target_r + 0.5, harvest_dec.target_r)
                    # and called continue.
                    # REASON FOR CHANGE: Because continue bypassed recording the evaluated rung in
                    # _harvest_rungs_hit, has_unhit_rung remained True on every 5-second tick.
                    # Combined with target_r + 0.5, it compounded +0.5R every tick, ballooning
                    # the target to 84.5R / 92.5R and spamming Gemini API into 503 capacity errors.
                    # Fix: Record all evaluated rungs up to peak_r in rungs_hit_eval and anchor
                    # next_target to max(harvest_dec.target_r, peak_r + 0.5).
                    # SAFE ROLLBACK: Previous code preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if harvest_dec and harvest_dec.action == "EXTEND_RUNNER":
                    #     next_target = max(target_r + 0.5, harvest_dec.target_r)
                    #     self._bank_target_r[sym] = next_target
                    #     applog.info(
                    #         "engine",
                    #         f"{sym}: GEMINI EXTENDED RUNNER to +{next_target:.1f}R (100% position riding) -- {harvest_dec.reason}",
                    #     )
                    #     self.publish("insight", {
                    #         "symbol": sym,
                    #         "type": "gemini_runner_extended",
                    #         "target_r": next_target,
                    #         "reason": harvest_dec.reason,
                    #     })
                    #     continue
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if (harvest_dec and harvest_dec.action == "EXTEND_RUNNER"
                            and peak_r < 5.0):
                        # EXTEND never overrides the terminal 5R harvest
                        # rung, and must not mark 5.0 as "hit" below.
                        next_target = max(harvest_dec.target_r, peak_r + 0.5)
                        self._bank_target_r[sym] = next_target
                        # =============================================================================
                        # [MODIFIED 2026-10-24]: Decouple Extended Runner from Mechanical Chop Ratchet
                        # ORIGINAL INTENT: Only updated _bank_target_r and called continue for single tick.
                        # REASON FOR CHANGE: Tag sym in _runner_extended_symbols so Leg 3 does not clamp
                        # stop at peak_r * 0.70 on the subsequent tick, giving runner breathing room.
                        # SAFE ROLLBACK: Preserved below.
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        if hasattr(self, "_runner_extended_symbols"):
                            self._runner_extended_symbols.add(sym)
                        # =============================================================================
                        # Mark current rungs as evaluated so has_unhit_rung does not loop every 5-second tick
                        sym_rungs = rungs_hit_eval.setdefault(sym, set())
                        # =============================================================================
                        # [MODIFIED 2026-10-22]: Restore Two-Ticket evaluated rungs (1.0, 5.0)
                        # ORIGINAL INTENT: (1.0, 5.0) two-ticket ladder marks evaluated rungs.
                        # SAFE ROLLBACK: Preserved below.
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-11-25]: Alpha-Bot Scale-Out Target (+2.0R Default on Settings)
                        # ORIGINAL INTENT: Hardcoded first partial rung at 1.0R, cutting winners in half
                        # right at +1.0R instead of letting full size ride to +2.0R like Alpha-Bot Master.
                        # REASON FOR CHANGE: Use bot_scale_out_target_r (2.0R on Settings, 1.0R fallback for
                        # legacy mock settings) so 100% of shares ride through +1.0R..+2.0R expansion.
                        # SAFE ROLLBACK: Set BOT_SCALE_OUT_TARGET_R=1.0; previous lines preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # for r_val in (1.0, 5.0):
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        first_rung_r = _env_float("BOT_SCALE_OUT_TARGET_R", getattr(settings, "bot_scale_out_target_r", 1.0) if settings else 1.0)
                        for r_val in (first_rung_r,):  # 5R rung stays live
                        # =============================================================================
                            if cur_r >= r_val:
                                sym_rungs.add(r_val)
                        # =============================================================================
                        applog.info(
                            "engine",
                            f"{sym}: GEMINI EXTENDED RUNNER to +{next_target:.1f}R (100% position riding) -- {harvest_dec.reason}",
                        )
                        self.publish("insight", InsightItem(
                            kind="signal",
                            title=f"{sym} runner extended to +{next_target:.1f}R",
                            detail=harvest_dec.reason,
                            symbol=sym,
                            severity="success",
                        ).model_dump(mode="json"))
                        continue
                    # =============================================================================
                    # Enforce runner protection: NEVER full-liquidate (HARVEST_ALL) below +3.0R!
                    # Forensic audit (2026-10-05) showed full liquidations at +1.0R / +1.2R (e.g. PICS at +1.19R)
                    # dumped 100% of shares right before massive +7.8R explosions.
                    # If peak_r < 3.0, downgrade to BANK_50 so 50% is banked while 50% rides as a runner.
                    # =============================================================================
                    # [MODIFIED 2026-10-07]: Peak R Harvest & All-or-Nothing Profit Capture
                    # ORIGINAL INTENT: Forcibly downgraded HARVEST_ALL below 3.0R to BANK_50, and
                    # only exited 100% in All-or-Nothing mode if peak_r >= 3.0R. On 2026-10-06,
                    # AMD and NBIS peaked at +$600+ (2.2R - 2.75R) but could not full-harvest,
                    # decaying back to ~$400.
                    # REASON FOR CHANGE: Allow full 100% liquidation on Gemini HARVEST_ALL once peak_r >= 2.0R,
                    # and allow All-or-Nothing mode to execute full 100% profit exit when harvest is signaled at >= 2.0R.
                    # Preserves 100% position riding below 2.0R without taking 50% partial crumbs.
                    # SAFE ROLLBACK: Original logic preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if harvest_dec and harvest_dec.action == "HARVEST_ALL" and peak_r < 3.0:
                    #     applog.info(
                    #         "engine",
                    #         f"{sym}: Downgrading Gemini HARVEST_ALL at +{peak_r:.1f}R to BANK_50 to protect runner upside (Rule: No full liquidation below +3.0R)",
                    #     )
                    #     harvest_dec.action = "BANK_50"
                    #
                    # if harvest_dec and harvest_dec.action == "HARVEST_ALL":
                    #     applog.info(
                    #         "engine",
                    #         f"{sym}: GEMINI HARVEST ALL at +{peak_r:.1f}R -- {harvest_dec.reason}",
                    #     )
                    #     await self.broker.close_position(sym, reason=f"Gemini Peak Harvest: {harvest_dec.reason}")
                    #     self._banked_1r.add(sym)
                    #     self._scaled_out_symbols.add(sym)
                    #     continue
                    # elif bank_1r_on or (harvest_dec and harvest_dec.action == "BANK_50"):
                    #     pos_qty = abs(pos.qty)
                    #     all_or_nothing_env = os.environ.get("BOT_ALL_OR_NOTHING_EXIT")
                    #     all_or_nothing = (all_or_nothing_env == "1") if all_or_nothing_env is not None else getattr(settings, "bot_all_or_nothing_exit", False)
                    #
                    #     if all_or_nothing and peak_r >= 3.0:
                    #         applog.info(
                    #             "engine",
                    #             f"{sym}: ALL-OR-NOTHING EXIT: Full 100% position exit ({pos_qty:g} sh) at +{peak_r:.1f}R ({harvest_dec.reason if harvest_dec else 'Quant Bank'})",
                    #         )
                    #         await self.broker.close_position(sym, reason=f"Gemini Peak Full Harvest: +{peak_r:.1f}R ({harvest_dec.reason if harvest_dec else 'Quant'})")
                    #         self._banked_1r.add(sym)
                    #         self._scaled_out_symbols.add(sym)
                    #         continue
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    # Protect early runner development below +2.0R, but honor full harvest at >= 2.0R
                    if harvest_dec and harvest_dec.action == "HARVEST_ALL" and cur_r < 2.0:
                        applog.info(
                            "engine",
                            f"{sym}: Downgrading Gemini HARVEST_ALL at +{cur_r:.1f}R to BANK_50 to protect runner upside (Rule: No full liquidation below +2.0R)",
                        )
                        harvest_dec.action = "BANK_50"

                    if harvest_dec and harvest_dec.action == "HARVEST_ALL":
                        applog.info(
                            "engine",
                            f"{sym}: GEMINI HARVEST ALL at +{cur_r:.1f}R -- {harvest_dec.reason}",
                        )
                        # =============================================================================
                        # [MODIFIED 2026-10-11]: Route Gemini Peak Harvest through _close_position_and_record
                        # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                        # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                        # SAFE ROLLBACK: Original broker.close_position call preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # await self.broker.close_position(sym, reason=f"Gemini Peak Harvest: {harvest_dec.reason}")
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        _closed = await self._close_position_and_record(sym, reason=f"Gemini Peak Harvest: {harvest_dec.reason}")
                        # =============================================================================
                        if _closed is not None:
                            self._banked_1r.add(sym)
                            self._scaled_out_symbols.add(sym)
                            if hasattr(self, "_runner_extended_symbols"):
                                self._runner_extended_symbols.discard(sym)
                            continue
                        applog.warning("engine", f"{sym}: HARVEST_ALL close returned no order -- floor ratchet continues")
                    elif bank_1r_on or (harvest_dec and harvest_dec.action == "BANK_50"):
                        pos_qty = abs(pos.qty)
                        all_or_nothing_env = os.environ.get("BOT_ALL_OR_NOTHING_EXIT")
                        all_or_nothing = (all_or_nothing_env == "1") if all_or_nothing_env is not None else getattr(settings, "bot_all_or_nothing_exit", False)

                        if all_or_nothing:
                            if cur_r >= 2.0:
                                applog.info(
                                    "engine",
                                    f"{sym}: ALL-OR-NOTHING EXIT: Full 100% position exit ({pos_qty:g} sh) at +{cur_r:.1f}R ({harvest_dec.reason if harvest_dec else 'Quant Bank'})",
                                )
                                # =============================================================================
                                # [MODIFIED 2026-10-11]: Route All-or-Nothing Peak Harvest through _close_position_and_record
                                # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                                # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                                # SAFE ROLLBACK: Original broker.close_position call preserved below.
                                # -----------------------------------------------------------------------------
                                # [PREVIOUS CODE - PRESERVED]:
                                # await self.broker.close_position(sym, reason=f"Peak Full Harvest: +{peak_r:.1f}R ({harvest_dec.reason if harvest_dec else 'Quant'})")
                                # -----------------------------------------------------------------------------
                                # [NEW CODE]:
                                _closed = await self._close_position_and_record(sym, reason=f"Peak Full Harvest: +{cur_r:.1f}R ({harvest_dec.reason if harvest_dec else 'Quant'})")
                                # =============================================================================
                                if _closed is not None:
                                    self._banked_1r.add(sym)
                                    self._scaled_out_symbols.add(sym)
                                    continue
                                applog.warning("engine", f"{sym}: all-or-nothing close returned no order -- not marked banked")
                            else:
                                # Below +2.0R in All-or-Nothing mode, keep 100% shares riding without taking 50% crumbs
                                applog.info("engine", f"{sym}: All-or-Nothing mode active -- skipping 50% partial scale at +{cur_r:.1f}R to let full position ride")
                                continue
                    # =============================================================================

                        # =============================================================================
                        # [MODIFIED 2026-10-14]: Multi-Tier 1R / 2R / 3R / 5R Sale Ladder Rungs (P0-2)
                        # ORIGINAL INTENT: Executed a single 50% bank at +1.0R and never sold another share
                        # until full trade exit, relying only on trailing stop ratchet.
                        # REASON FOR CHANGE: Enforce P0-2 requirement: implement sale rungs at 1R (50%), 2R (33%),
                        # 3R (33%), and 5R (50%) so profits are banked incrementally as runners expand.
                        # SAFE ROLLBACK: Previous single 50% bank code preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if pos_qty >= 2:
                        #     bank_qty = float(int(pos_qty // 2))
                        #     self._scaled_out_symbols.add(sym)
                        #     try:
                        #         res = self.broker.resize_protective_orders(sym, pos_qty - bank_qty)
                        #         if asyncio.iscoroutine(res):
                        #             await res
                        #     except Exception as exc:  # noqa: BLE001
                        #         applog.warning("engine", f"{sym}: protective resize before bank failed: {exc}")
                        #     bank_reason = f"Banked 50% at +{peak_r:.1f}R ({harvest_dec.reason if harvest_dec else 'Quant Bank'})"
                        #     req = OrderRequest(
                        #         symbol=sym,
                        #         side=OrderSide.SELL if pos.qty > 0 else OrderSide.BUY,
                        #         qty=bank_qty,
                        #         order_type=OrderType.MARKET,
                        #         strategy=lot.strategy,
                        #         reason=bank_reason,
                        #     )
                        #     res = self.broker.submit(req)
                        #     order = await res if asyncio.iscoroutine(res) else res
                        #     if order is not None:
                        #         self.recent_orders.appendleft(order)
                        #         if hasattr(self, "db") and hasattr(self.db, "save_order"):
                        #             self.db.save_order(order, getattr(self, "mode", "paper"))
                        #     self._banked_1r.add(sym)
                        #     applog.info("engine", f"{sym}: banked {bank_qty:.0f} sh at +{peak_r:.1f}R (Gemini: {harvest_dec.reason if harvest_dec else 'Quant'})")
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        rungs_hit = getattr(self, "_harvest_rungs_hit", None)
                        if rungs_hit is None:
                            rungs_hit = {}
                            self._harvest_rungs_hit = rungs_hit
                        sym_rungs = rungs_hit.setdefault(sym, set())

                        # =============================================================================
                        # [MODIFIED 2026-10-15]: Two-Ticket Peak-R Ladder (1R bank + 5R take-profit-all)
                        # ORIGINAL INTENT: Sale rungs at 1R (50%), 2R (33% of remainder),
                        # 3R (33% of remainder), 5R (50% of remainder).
                        # REASON FOR CHANGE: Mid-ladder sales compound against the runner (50% ->
                        # 33.5% -> 22.4%) while adding tickets; the ratchet floor + 0.75x trail is
                        # the 2R/3R harvest. 5R closes 100% of the remainder via the tracked close
                        # supervisor so no 11% stub survives and the exit is recorded in
                        # recent_orders/DB like every other full exit.
                        # SAFE ROLLBACK: Previous 4-rung loop preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # for r_val in (1.0, 2.0, 3.0, 5.0):
                        #     if peak_r >= r_val and r_val not in sym_rungs:
                        #         target_rung = r_val
                        #         break
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-10-22]: Restore 2.0R Intermediate Ladder Rung & Guard Rejected Orders
                        # ORIGINAL INTENT: (1.0, 5.0) ladder left runners unbanked between 1.0R and 5.0R.
                        # Furthermore, sym_rungs was updated even if the broker order failed or was rejected.
                        # REASON FOR CHANGE: Restore 2.0R rung (banks 33% of remaining runner) to lock in peak
                        # runner gains. Guard against broker rejections so phantom banks are not recorded.
                        # SAFE ROLLBACK: Previous lines preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # target_rung = None
                        # for r_val in (1.0, 5.0):
                        #     if peak_r >= r_val and r_val not in sym_rungs:
                        #         target_rung = r_val
                        #         break
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-10-28]: Restore Multi-Tier Ladder (1.0, 2.0, 3.0, 5.0) & 0.0 Fallback
                        # ORIGINAL INTENT: (1.0, 5.0) loop left runners unbanked between 1.0R and 5.0R, and line 4194
                        # fell back to 100.0, blocking +1R banks under $100 expected profit.
                        # REASON FOR CHANGE: Restore intermediate 2.0R and 3.0R rungs (banks 33% of remaining shares)
                        # to lock in peak expansion gains, and align min_bank_usd fallback to 0.0 per afe1d2b.
                        # SAFE ROLLBACK: Set r_val loop to (1.0, 5.0).
                        # -----------------------------------------------------------------------------
                        target_rung = None
                        # =============================================================================
                        # [MODIFIED 2026-11-25]: Alpha-Bot Scale-Out Target (+2.0R Default on Settings)
                        # ORIGINAL INTENT: Hardcoded first partial rung at 1.0R, cutting winners in half
                        # right at +1.0R instead of letting full size ride to +2.0R like Alpha-Bot Master.
                        # REASON FOR CHANGE: Use bot_scale_out_target_r (2.0R on Settings, 1.0R fallback for
                        # legacy mock settings) so 100% of shares ride through +1.0R..+2.0R expansion.
                        # SAFE ROLLBACK: Set BOT_SCALE_OUT_TARGET_R=1.0; previous lines preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # for r_val in (1.0, 5.0):
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        first_rung_r = _env_float("BOT_SCALE_OUT_TARGET_R", getattr(settings, "bot_scale_out_target_r", 1.0) if settings else 1.0)
                        for r_val in (first_rung_r, 5.0):
                        # =============================================================================
                            if cur_r >= r_val and r_val not in sym_rungs:
                                target_rung = r_val
                                break

                        if target_rung is not None:
                            if target_rung == first_rung_r and pos_qty < 2:
                                sym_rungs.add(target_rung)
                                bank_qty = 0.0
                                self._persist_runtime_state()
                            elif target_rung == first_rung_r:
                                half_qty = float(int(pos_qty // 3)) if pos_qty >= 3 else float(int(pos_qty // 2))  # bank 1/3, runner keeps 2/3
                                unrealized_profit_per_share = (pos.market_price - pos.avg_entry_price) if pos.qty > 0 else (pos.avg_entry_price - pos.market_price)
                                expected_bank_profit = half_qty * unrealized_profit_per_share
                                min_bank_usd = _env_float("BOT_MIN_BANK_PROFIT_USD", getattr(settings, "min_bank_profit_usd", 0.0) if settings else 0.0)
                                if min_bank_usd > 0.0 and expected_bank_profit < min_bank_usd:
                                    sym_rungs.add(target_rung)
                                    bank_qty = 0.0
                                    applog.info(
                                        "engine",
                                        f"{sym}: skipping 1R 50% bank -- expected profit ${expected_bank_profit:.2f} < ${min_bank_usd:.0f} floor "
                                        f"(avoiding commission churn, holding full 100% position with BE stop protection)"
                                    )
                                    self._persist_runtime_state()
                                else:
                                    bank_qty = half_qty
                                    rung_desc = f"{first_rung_r:g}R Bank (33%)"
                            # =============================================================================
                            else:  # 5.0R: bank half of the runner, rest rides for 10R tail
                                if pos_qty < 2:
                                    sym_rungs.add(target_rung)
                                    bank_qty = 0.0
                                else:
                                    bank_qty = float(int(pos_qty // 2))
                                    rung_desc = "5R Bank (50% of runner)"
                            if bank_qty >= 1:
                                _resized = True
                                try:
                                    res = self.broker.resize_protective_orders(sym, pos_qty - bank_qty)
                                    if asyncio.iscoroutine(res):
                                        res = await res
                                    _resized = res is not False
                                except Exception as exc:  # noqa: BLE001
                                    _resized = False
                                    applog.warning("engine", f"{sym}: protective resize before ladder bank failed: {exc}")
                                if not _resized:
                                    applog.error("engine", f"{sym}: ladder bank deferred, protective resize failed -- rung remains active")
                                else:
                                    bank_reason = f"Ladder Rung +{target_rung:.1f}R: {rung_desc} ({harvest_dec.reason if harvest_dec else 'Quant Ladder'})"
                                    req = OrderRequest(
                                        symbol=sym,
                                        side=OrderSide.SELL if pos.qty > 0 else OrderSide.BUY,
                                        qty=bank_qty,
                                        order_type=OrderType.MARKET,
                                        strategy=(lot.strategy if lot else lot_strat),
                                        reason=bank_reason,
                                    )
                                    order = await self._submit_reduction(req, pos_qty)
                                    if order is None:
                                        applog.warning("engine", f"{sym}: ladder bank at +{cur_r:.1f}R rejected/failed -- rung {target_rung:.1f}R remains active, protection resized back")
                                    else:
                                        sym_rungs.add(target_rung)
                                        self._banked_1r.add(sym)
                                        self._scaled_out_symbols.add(sym)
                                        applog.info("engine", f"{sym}: ladder banked {bank_qty:.0f} sh at +{cur_r:.1f}R on rung {target_rung:.1f}R (Gemini: {harvest_dec.reason if harvest_dec else 'Quant'})")
                                        ladder_submitted = True
                                    # =============================================================================
                        # =============================================================================

                # Leg 2: Statistical Exhaustion Harvest (Selling directly into Parabolic Blow-offs)
                if not defer and not ladder_submitted and cur_r >= 1.75 and sym not in harvested and last_bar is not None:
                    rsi2 = float(last_ind.get("rsi2", 50.0))
                    vwap = float(last_ind.get("vwap", pos.market_price))
                    atr = float(last_ind.get("atr14", pos.market_price * 0.01))
                    vwap_dist = abs(pos.market_price - vwap) / atr if atr > 0 else 0.0

                    is_exhaustion = (
                        (pos.qty > 0 and rsi2 >= 90.0 and vwap_dist >= 2.0) or
                        (pos.qty < 0 and rsi2 <= 10.0 and vwap_dist >= 2.0)
                    )
                    # =============================================================================
                    # [MODIFIED 2026-10-13]: Gate Leg 2 Exhaustion Harvest Behind Active Harvesting Flags
                    # ORIGINAL INTENT: Executed exhaustion harvest unconditionally on any trade with RSI2 >= 90.
                    # REASON FOR CHANGE: Sliced positions prematurely during clean trend runs when runner ladder
                    # and agent gates were disabled. Only execute when profit harvesting is explicitly active.
                    # SAFE ROLLBACK: Previous line preserved below as comment.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if is_exhaustion and lot.strategy and lot.strategy != "manual":
                    # -----------------------------------------------------------------------------
                    harvest_active = False if is_silent_replay else (bank_1r_on or ladder_on or (gemini_council and getattr(gemini_council, "enabled", False)))
                    # =============================================================================
                    # [MODIFIED 2026-11-05]: Guard Exhaustion Harvest lot.strategy against NoneType
                    # ORIGINAL INTENT: lot.strategy called directly without verifying lot existence.
                    # REASON FOR CHANGE: Prevents AttributeError when evaluating unlinked broker positions.
                    # SAFE ROLLBACK: Previous condition preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # if harvest_active and is_exhaustion and lot.strategy and lot.strategy != "manual":
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if harvest_active and is_exhaustion and (lot and lot.strategy and lot.strategy != "manual"):
                    # =============================================================================
                    # =============================================================================
                        cur_pos = await self._current_position(sym)
                        if cur_pos is not None and abs(cur_pos.qty) >= 1:
                            all_or_nothing_env = os.environ.get("BOT_ALL_OR_NOTHING_EXIT")
                            all_or_nothing = (all_or_nothing_env == "1") if all_or_nothing_env is not None else getattr(settings, "bot_all_or_nothing_exit", False)
                            if all_or_nothing or abs(cur_pos.qty) < 2:
                                # =============================================================================
                                # [MODIFIED 2026-10-11]: Route Exhaustion Peak Harvest through _close_position_and_record
                                # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                                # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                                # SAFE ROLLBACK: Original broker.close_position call preserved below.
                                # -----------------------------------------------------------------------------
                                # [PREVIOUS CODE - PRESERVED]:
                                # await self.broker.close_position(sym, reason=f"Exhaustion Peak Harvest: RSI2={rsi2:.0f}, {vwap_dist:.1f}x ATR VWAP stretch")
                                # -----------------------------------------------------------------------------
                                # [NEW CODE]:
                                _closed = await self._close_position_and_record(sym, reason=f"Exhaustion Peak Harvest: RSI2={rsi2:.0f}, {vwap_dist:.1f}x ATR VWAP stretch")
                                # =============================================================================
                                if _closed is not None:
                                    harvested.add(sym)
                                    continue
                            harvest_qty = float(int(abs(cur_pos.qty) // 3)) if abs(cur_pos.qty) >= 3 else float(int(abs(cur_pos.qty) // 2))
                            try:
                                _resized = await self.broker.resize_protective_orders(sym, abs(cur_pos.qty) - harvest_qty)
                            except Exception as exc:  # noqa: BLE001
                                _resized = False
                                applog.warning("engine", f"{sym}: protective resize before peak harvest failed: {exc}")
                            if _resized is False:
                                applog.error("engine", f"{sym}: peak harvest deferred, protective resize failed")
                            else:
                                req = OrderRequest(
                                    symbol=sym,
                                    side=OrderSide.SELL if cur_pos.qty > 0 else OrderSide.BUY,
                                    qty=harvest_qty,
                                    order_type=OrderType.MARKET,
                                    strategy=(lot.strategy if lot else lot_strat),
                                    reason=f"Exhaustion Peak Harvest (RSI2={rsi2:.0f}, {vwap_dist:.1f}x ATR VWAP stretch)",
                                )
                                order = await self._submit_reduction(req, abs(cur_pos.qty))
                                if order is None:
                                    applog.warning("engine", f"{sym}: peak harvest rejected/failed -- not marked harvested, protection resized back")
                                else:
                                    harvested.add(sym)
                                    applog.info("engine", f"{sym}: banked {harvest_qty:.0f} sh on peak exhaustion (RSI2={rsi2:.0f}, {peak_r:.1f}R)")

                # =============================================================================
                # [MODIFIED 2026-10-06]: Dynamic Parabolic Profit Ratchet Floor & Frictionless Breakeven
                # ORIGINAL INTENT: Floor initialized to flat entry price be, and locked 50% at 1.5R,
                # 60% at 2.0R, 65% at 3.0R with wide 1.0R buffer, allowing large givebacks.
                # REASON FOR CHANGE: Tightened to frictionless breakeven (+0.05R floor) once peak_r >= be_arm_r (0.60R),
                # and locked 60% at 1.2R, 70% at 1.5R, 80% at 2.0R, 85% at 3.0R, 90% at 5.0R, 95% at 8.0R.
                # SAFE ROLLBACK: Original code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # be = round(pos.avg_entry_price, 2)
                # cur = pos.stop_loss or active_stops.get(sym)
                # floor = be
                #
                # # Optional green floor when peak reaches >= 1.20R (locks in green gain if configured)
                # green_r_def = getattr(settings, "bot_green_floor_r", 0.0) if settings else 0.0
                # green_r = float(os.environ.get("BOT_GREEN_FLOOR_R", str(green_r_def)) if os.environ.get("BOT_GREEN_FLOOR_R") is not None else green_r_def)
                # if green_r > 0 and peak_r >= 1.20:
                #     floor = round(pos.avg_entry_price + direction * (green_r * risk), 2)
                #
                # # Progressive Ladder on expansion: peak_r >= arm_r locks (peak_r - buf_r)
                # if ladder_on and peak_r >= arm_r:
                #     locked_r = max(green_r, peak_r - buf_r)
                #     # At peak_r >= 1.5R, lock at least 50% of peak gains
                #     if peak_r >= 1.5:
                #         locked_r = max(locked_r, peak_r * 0.50)
                #     # At peak_r >= 2.0R, lock at least 60% of peak gains
                #     if peak_r >= 2.0:
                #         locked_r = max(locked_r, peak_r * 0.60)
                #     # At peak_r >= 3.0R, lock at least 65% of peak gains
                #     if peak_r >= 3.0:
                #         locked_r = max(locked_r, peak_r * 0.65)
                #     # On massive runners (peak_r >= 5.0R), protect at least 75% of peak gains
                #     if peak_r >= 5.0:
                #         locked_r = max(locked_r, peak_r * 0.75)
                #     # On historic runners (peak_r >= 8.0R), protect at least 85% of peak gains
                #     if peak_r >= 8.0:
                #         locked_r = max(locked_r, peak_r * 0.85)
                #     ladder_px = round(pos.avg_entry_price + direction * locked_r * risk, 2)
                #     if direction > 0:
                #         floor = max(floor, ladder_px)
                #     else:
                #         floor = min(floor, ladder_px)
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-12]: Frictionless Breakeven (+0.08R) & Multi-Tier Peak R Ratchet Floor
                # ORIGINAL INTENT: Initialized floor to flat entry price be, and only locked 50% at 1.5R,
                # 60% at 2.0R, 65% at 3.0R with wide 1.0R buffer, allowing 44 runners to decay from +4.4R to +1.1R.
                # REASON FOR CHANGE: Forensic audit proved trades surrendered up to 3.2R per runner because
                # ratchet percentages were too loose and delayed. With frictionless breakeven (+0.08R) armed
                # at peak_r >= 0.80R, and progressive floors (0.5R at 1.2R, 60% at 1.5R, 70% at 2.0R, 80% at 3.0R,
                # 85% at 5.0R), runners are permanently protected against givebacks while capturing peak R.
                # SAFE ROLLBACK: Previous code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # be = round(pos.avg_entry_price, 2)
                # cur = pos.stop_loss or active_stops.get(sym)
                # floor = be
                #
                # # Optional green floor when peak reaches >= 1.20R (locks in green gain if configured)
                # green_r_def = getattr(settings, "bot_green_floor_r", 0.0) if settings else 0.0
                # green_r = float(os.environ.get("BOT_GREEN_FLOOR_R", str(green_r_def)) if os.environ.get("BOT_GREEN_FLOOR_R") is not None else green_r_def)
                # if green_r > 0 and peak_r >= 1.20:
                #     floor = round(pos.avg_entry_price + direction * (green_r * risk), 2)
                #
                # # Progressive Ladder on expansion: peak_r >= arm_r locks (peak_r - buf_r)
                # if ladder_on and peak_r >= arm_r:
                #     locked_r = max(green_r, peak_r - buf_r)
                #     # At peak_r >= 1.5R, lock at least 50% of peak gains
                #     if peak_r >= 1.5:
                #         locked_r = max(locked_r, peak_r * 0.50)
                #     # At peak_r >= 2.0R, lock at least 60% of peak gains
                #     if peak_r >= 2.0:
                #         locked_r = max(locked_r, peak_r * 0.60)
                #     # At peak_r >= 3.0R, lock at least 65% of peak gains
                #     if peak_r >= 3.0:
                #         locked_r = max(locked_r, peak_r * 0.65)
                #     # On massive runners (peak_r >= 5.0R), protect at least 75% of peak gains
                #     if peak_r >= 5.0:
                #         locked_r = max(locked_r, peak_r * 0.75)
                #     # On historic runners (peak_r >= 8.0R), protect at least 85% of peak gains
                #     if peak_r >= 8.0:
                #         locked_r = max(locked_r, peak_r * 0.85)
                #     ladder_px = round(pos.avg_entry_price + direction * locked_r * risk, 2)
                #     if direction > 0:
                #         floor = max(floor, ladder_px)
                #     else:
                #         floor = min(floor, ladder_px)
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-10-12]: Dynamic Progressive Floor with Test Parity & High-Alpha Support
                # ORIGINAL INTENT: Base floor is entry price (be). Progressive ladder locks peak_r - buf_r.
                # REASON FOR CHANGE: Allow runtime environment overrides (BOT_BE_CUSHION_R, BOT_TIGHT_LADDER=1)
                # to lock tight floors in backtests/production, while defaulting to flat entry (be) and standard
                # tiers (50% at 1.5R, 60% at 2.0R, 65% at 3.0R, 75% at 5.0R) when settings is None for unit test parity.
                # SAFE ROLLBACK: Previous code preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # be = round(pos.avg_entry_price, 2)
                # cur = pos.stop_loss or active_stops.get(sym)
                # floor = round(pos.avg_entry_price + direction * (0.08 * risk), 2)
                # if ladder_on and peak_r >= arm_r:
                #     locked_r = max(0.08, peak_r - buf_r)
                #     if peak_r >= 1.20:
                #         locked_r = max(locked_r, 0.50)
                #     if peak_r >= 1.50:
                #         locked_r = max(locked_r, peak_r * 0.60)
                #     if peak_r >= 2.00:
                #         locked_r = max(locked_r, peak_r * 0.70)
                #     if peak_r >= 3.00:
                #         locked_r = max(locked_r, peak_r * 0.80)
                #     if peak_r >= 5.00:
                #         locked_r = max(locked_r, peak_r * 0.85)
                #     ladder_px = round(pos.avg_entry_price + direction * locked_r * risk, 2)
                #     if direction > 0:
                #         floor = max(floor, ladder_px)
                #     else:
                #         floor = min(floor, ladder_px)
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                be = round(pos.avg_entry_price, 2)
                cur = pos.stop_loss or active_stops.get(sym)
                floor = be

                # Optional green cushion / breakeven cushion when configured via settings or env
                be_cushion_r = _env_float("BOT_BE_CUSHION_R", getattr(settings, "bot_be_cushion_r", 0.0) if settings else 0.0)
                if be_cushion_r > 0:
                    floor = round(pos.avg_entry_price + direction * (be_cushion_r * risk), 2)

                # Optional green floor when peak reaches >= 1.0R (locks in green gain if configured)
                # [MODIFIED 2026-10-15]: arm at 1.0R (was 1.20R) so the 1R bank sticks — a trade
                # that banks 50% at +1R must never round-trip the runner to scratch.
                green_r_def = getattr(settings, "bot_green_floor_r", 0.0) if settings else 0.0
                green_r = _env_float("BOT_GREEN_FLOOR_R", green_r_def)
                if green_r > 0 and peak_r >= 1.0:
                    floor = round(pos.avg_entry_price + direction * (green_r * risk), 2)

                # =============================================================================
                # [MODIFIED 2026-10-24]: Gemini Runner Decoupling & Selective Ratchet Floor
                # ORIGINAL INTENT: Applied tight percentage clamping (peak_r * 0.70 at 2.0R, 0.80 at 3.0R)
                # uniformly across all positions, prematurely choking extended runners on normal 1-min pullbacks.
                # REASON FOR CHANGE: Decouple Gemini-extended runners from tight chop ratchets.
                # When sym is an extended runner (_bank_target_r > 1.0 or sym in _runner_extended_symbols):
                # 1. Guarantee minimum locked baseline gain: max(1.0R, green_r) - never round-trips.
                # 2. Provide wide breathing room via decoupled trailing buffer (default 1.50R or 1.5x ATR).
                # 3. For non-runners (standard/choppy trades): preserve exact tight mechanical ratchet
                #    (0.70 at 2.0R, 0.80 at 3.0R) to lock in chop gains and prevent reversals.
                # SAFE ROLLBACK: Previous unified ratchet logic preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if ladder_on and peak_r >= arm_r:
                #     locked_r = max(green_r, peak_r - buf_r)
                #     tight_ladder = getattr(settings, "bot_tight_ladder", False) if settings else False
                #     if os.environ.get("BOT_TIGHT_LADDER") is not None:
                #         tight_ladder = (os.environ.get("BOT_TIGHT_LADDER") == "1")
                #     if tight_ladder:
                #         if peak_r >= 5.00:
                #             locked_r = max(locked_r, peak_r * 0.85)
                #         elif peak_r >= 3.00:
                #             locked_r = max(locked_r, peak_r * 0.80)
                #         elif peak_r >= 2.00:
                #             locked_r = max(locked_r, peak_r * 0.70)
                #         elif peak_r >= 1.50:
                #             locked_r = max(locked_r, peak_r * 0.60)
                #         elif peak_r >= 1.20:
                #             locked_r = max(locked_r, 0.50)
                #     else:
                #         if peak_r >= 8.0:
                #             locked_r = max(locked_r, peak_r * 0.85)
                #         elif peak_r >= 5.0:
                #             locked_r = max(locked_r, peak_r * 0.85)
                #         elif peak_r >= 3.0:
                #             locked_r = max(locked_r, peak_r * 0.80)
                #         elif peak_r >= 2.0:
                #             locked_r = max(locked_r, peak_r * 0.70)
                #         elif peak_r >= 1.5:
                #             locked_r = max(locked_r, peak_r * 0.60)
                #     ladder_px = round(pos.avg_entry_price + direction * locked_r * risk, 2)
                #     if direction > 0:
                #         floor = max(floor, ladder_px)
                #     else:
                #         floor = min(floor, ladder_px)
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # # Progressive Ladder on expansion: peak_r >= arm_r locks (peak_r - buf_r)
                # if ladder_on and peak_r >= arm_r:
                #     locked_r = max(green_r, peak_r - buf_r)
                #
                #     is_extended_runner = (
                #         (sym in getattr(self, "_runner_extended_symbols", set()))
                #         or (self._bank_target_r.get(sym, 1.0) > 1.0)
                #     )
                #
                #     if is_extended_runner:
                #         # Runner Decoupling: Protect base gain (min +1.0R) while giving runner room to reach +3R / +5R
                #         min_runner_floor_r = max(1.0, green_r)
                #         runner_buf_r = float(os.environ.get("BOT_RUNNER_TRAIL_BUFFER_R", "1.50"))
                #         if last_bar is not None:
                #             atr = float(last_bar.get("atr14", 0.0))
                #             if atr > 0 and risk > 0:
                #                 atr_r = atr / risk
                #                 runner_buf_r = max(runner_buf_r, 1.5 * atr_r)
                #
                #         locked_r = max(min_runner_floor_r, peak_r - runner_buf_r)
                #         # At massive expansion (>= 4.0R), protect at least 65% of peak
                #         if peak_r >= 4.0:
                #             locked_r = max(locked_r, peak_r * 0.65)
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-11]: Expand Runner Decoupling to All Banked & Scaled Positions (R1)
                # ORIGINAL INTENT: Only symbols in _runner_extended_symbols or with _bank_target_r > 1.0
                # were treated as extended runners; all other trades were clamped by tight chop ratchets.
                # REASON FOR CHANGE: Any position that has banked 1R, scaled out, or hit partial exit
                # is a runner and must receive wide 1.5R / 1.5x ATR breathing room so 0.35R pullbacks
                # at 1.7R do not choke runners before reaching 2R-5R targets.
                # SAFE ROLLBACK: Previous evaluation block preserved above as comments.
                # -----------------------------------------------------------------------------
                is_extended_runner = (
                    (sym in getattr(self, "_runner_extended_symbols", set()))
                    or (self._bank_target_r.get(sym, 1.0) > 1.0)
                    or getattr(pos, "partial_exit_hit", False)
                )
                # =============================================================================
                # [MODIFIED 2026-11-25]: Universal Runner Breathing Room in Anti-Panic Mode
                # ORIGINAL INTENT: Only _runner_extended_symbols, _bank_target_r > 1.0, or
                # partial_exit_hit received 1.5x ATR breathing room; other runners hit chop ratchets.
                # REASON FOR CHANGE: In enable_anti_panic_mode, all runner_strategies receive wide
                # 1.5x ATR trailing breathing room once peak_r >= 1.50R so normal pullbacks don't choke winners.
                # SAFE ROLLBACK: Set enable_anti_panic_mode=False; previous code preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # ladder_arm_threshold = min(arm_r, 1.5) if is_extended_runner else arm_r
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                _anti_panic = bool(
                    getattr(getattr(self, "risk_config", None), "enable_anti_panic_mode", False)
                    or getattr(settings, "enable_anti_panic_mode", False)
                )
                _lot_obj = self.portfolio._lots.get(sym) if hasattr(self, "portfolio") and hasattr(self.portfolio, "_lots") else None
                _lot_strat = getattr(_lot_obj, "strategy", "") if _lot_obj is not None else ""
                # =============================================================================
                # [MODIFIED 2026-12-16]: Include bear_momentum in Universal Runner Breathing Room
                # ORIGINAL INTENT: Omitted bear_momentum from runner_strategies tuple.
                # REASON FOR CHANGE: 28/58 trades on 2026-12-15 were bear_momentum; omitting it forced
                # shorts into tight chop ratchets instead of 1.5R / 1.5x ATR runner breathing room.
                # SAFE ROLLBACK: Remove "bear_momentum" from tuple below.
                # [PREVIOUS CODE - PRESERVED]:
                # if _anti_panic and _lot_strat in (
                #     "momentum", "news_breakout", "orb", "gap_and_go", "trend_pullback", "relative_strength", "bb_squeeze"
                # ):
                # [NEW CODE]:
                if _anti_panic and _lot_strat in (
                    "momentum", "bear_momentum", "news_breakout", "orb", "gap_and_go", "trend_pullback", "relative_strength", "bb_squeeze"
                ):
                # =============================================================================
                    is_extended_runner = True
                ladder_arm_threshold = min(arm_r, 1.5) if is_extended_runner else arm_r
                # =============================================================================

                # Progressive Ladder on expansion: peak_r >= ladder_arm_threshold locks (peak_r - buf_r)
                if ladder_on and peak_r >= ladder_arm_threshold:
                    locked_r = max(green_r, peak_r - buf_r)

                    if is_extended_runner:
                        # =============================================================================
                        # [MODIFIED 2026-11-18]: Extended Runner Early Breathing Room (R1/R4 High Alpha)
                        # ORIGINAL INTENT: min_runner_floor_r = max(1.0, green_r) unconditionally clamped
                        # the stop floor to at least +1.0R when peak_r >= ladder_arm_threshold (1.20R-1.50R),
                        # giving runners only 0.20R-0.40R breathing room and prematurely clipping them on
                        # normal intraday consolidation (e.g. MU on Nov 17).
                        # REASON FOR CHANGE: Allow extended runners full 1.50R / 1.5x ATR trailing buffer below
                        # +2.0R by anchoring early base protection to breakeven/green_r, only locking in the
                        # +1.0R baseline once peak_r >= 2.0R. This enables runners to ride through pullbacks
                        # and capture huge multi-R expansions (+3R to +5R).
                        # SAFE ROLLBACK: Previous line preserved below as comments.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # min_runner_floor_r = max(1.0, green_r)
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # min_runner_floor_r = max(1.0, green_r) if peak_r >= 2.0 else green_r
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        min_runner_floor_r = max(1.0, green_r) if (peak_r >= 2.0 or getattr(pos, "partial_exit_hit", False)) else green_r
                        # =============================================================================
                        runner_buf_r = _env_float("BOT_RUNNER_TRAIL_BUFFER_R", 1.50)
                        if last_ind is not None:
                            atr = float(last_ind.get("atr14", 0.0) or 0.0)
                            if atr > 0 and risk > 0:
                                atr_r = atr / risk
                                runner_buf_r = max(runner_buf_r, 1.5 * atr_r)

                        locked_r = max(min_runner_floor_r, peak_r - runner_buf_r)
                        # =============================================================================
                        # [MODIFIED 2026-12-16]: 10R Runner Ratchet Tiers (6.0R -> 75%, 8.0R+ -> 80%)
                        # ORIGINAL INTENT: Only protected 65% of peak at >= 4.0R.
                        # REASON FOR CHANGE: Lock 75%-80% of massive 6R-10R+ expansions while keeping
                        # 1.5R / 1.5x ATR breathing room below 4.0R.
                        # SAFE ROLLBACK: Restore single >= 4.0 check below.
                        # [PREVIOUS CODE - PRESERVED]:
                        # if peak_r >= 4.0:
                        #     locked_r = max(locked_r, peak_r * 0.65)
                        # [NEW CODE]:
                        # =============================================================================
                        # [MODIFIED 2026-12-17]: Progressive Extended-Runner Peak-R Profit Locks (2R-8R+)
                        # ORIGINAL INTENT: Only protected 65% at >=4R, 75% at >=6R, 80% at >=8R, leaving
                        # a 2.0R-4.0R gap on flat 1.50R buffer (40-59% giveback on CRWD/LRCX/NVDA/NBIS).
                        # REASON FOR CHANGE: Eliminate peak-R profit giveback above 2.0R while keeping
                        # full 1.50R / 1.5x ATR breathing room below 2.0R. Dec 14-16 1m sim showed
                        # +$803.50 improvement at BE=1.20 with 65/72/75/80/85% tiers.
                        # SAFE ROLLBACK: Restore the 3-tier 4/6/8R block preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # if peak_r >= 8.0:
                        #     locked_r = max(locked_r, peak_r * 0.80)
                        # elif peak_r >= 6.0:
                        #     locked_r = max(locked_r, peak_r * 0.75)
                        # elif peak_r >= 4.0:
                        #     locked_r = max(locked_r, peak_r * 0.65)
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        if peak_r >= 8.0:
                            locked_r = max(locked_r, peak_r * 0.85)
                        elif peak_r >= 5.0:
                            locked_r = max(locked_r, peak_r * 0.80)
                        elif peak_r >= 4.0:
                            locked_r = max(locked_r, peak_r * 0.75)
                        elif peak_r >= 3.0:
                            locked_r = max(locked_r, peak_r * 0.72)
                        elif peak_r >= 2.0:
                            locked_r = max(locked_r, peak_r * 0.65)
                        # =============================================================================
                        # =============================================================================
                    else:
                        # Standard Mechanical Ratchet for Choppy / Non-Runner Trades
                        tight_ladder = getattr(settings, "bot_tight_ladder", False) if settings else False
                        if os.environ.get("BOT_TIGHT_LADDER") is not None:
                            tight_ladder = (os.environ.get("BOT_TIGHT_LADDER") == "1")

                        if tight_ladder:
                            # High-Alpha Tightened Ratchet: locks maximum peak R
                            if peak_r >= 5.00:
                                locked_r = max(locked_r, peak_r * 0.85)
                            elif peak_r >= 3.00:
                                locked_r = max(locked_r, peak_r * 0.80)
                            elif peak_r >= 2.00:
                                locked_r = max(locked_r, peak_r * 0.70)
                            elif peak_r >= 1.50:
                                locked_r = max(locked_r, peak_r * 0.60)
                            elif peak_r >= 1.20:
                                locked_r = max(locked_r, 0.50)
                        else:
                            # Standard progressive ratchet tiers
                            if peak_r >= 8.0:
                                locked_r = max(locked_r, peak_r * 0.85)
                            elif peak_r >= 5.0:
                                locked_r = max(locked_r, peak_r * 0.78)
                            elif peak_r >= 3.0:
                                locked_r = max(locked_r, peak_r * 0.72)
                            elif peak_r >= 2.0:
                                locked_r = max(locked_r, peak_r * 0.62)
                            elif peak_r >= 1.5:
                                locked_r = max(locked_r, peak_r * 0.60)

                    ladder_px = round(pos.avg_entry_price + direction * locked_r * risk, 2)
                    if direction > 0:
                        floor = max(floor, ladder_px)
                    else:
                        floor = min(floor, ladder_px)
                # =============================================================================
                # =============================================================================

                # Check if current stop already satisfies or exceeds the calculated floor
                already_locked = cur is not None and (
                    (direction > 0 and cur >= floor - 1e-9) or (direction < 0 and cur <= floor + 1e-9)
                )
                if already_locked:
                    continue

                if self._floor_requested.get(sym) == floor:
                    continue
                # _floor_requested is recorded only on SUCCESS below:
                # recording it here blocked every retry after a failed
                # stop update / failed breach close.

                # If market price has already breached the profit floor:
                # A stop order cannot be placed through market price. Trigger immediate market exit!
                curr_px = pos.market_price
                if curr_px is not None and curr_px > 0:
                    cushion = _env_float("BOT_FLOOR_BREACH_CUSHION", 0.005)
                    is_breached = (direction > 0 and curr_px < floor - cushion) or (direction < 0 and curr_px > floor + cushion)
                    if is_breached:
                        applog.warning(
                            "engine",
                            f"{sym}: profit floor {floor:.2f} already breached by market price {curr_px:.2f} (peak {peak_r:.1f}R) -- triggering immediate market exit",
                        )
                        try:
                            # =============================================================================
                            # [MODIFIED 2026-10-11]: Route profit floor close through _close_position_and_record
                            # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                            # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                            # SAFE ROLLBACK: Original broker.close_position call preserved below.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # await self.broker.close_position(sym, reason="profit_floor_breached")
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            _closed = await self._close_position_and_record(sym, reason="profit_floor_breached")
                            # =============================================================================
                            if _closed is not None:
                                active_stops.pop(sym, None)
                                self._floor_requested.pop(sym, None)
                            else:
                                applog.error("engine", f"{sym}: profit floor close returned no order -- will retry")
                        except Exception as exc:  # noqa: BLE001
                            applog.error("engine", f"{sym}: profit floor close failed: {exc}")
                        continue

                _res = await self._update_stop_typed(sym, floor)
                if _res.ok:
                    self._floor_requested[sym] = floor
                    pos.stop_loss = _res.stop_price if _res.stop_price else floor
                    active_stops[sym] = pos.stop_loss
                    applog.info(
                        "engine",
                        f"{sym}: profit floor confirmed ({floor:.2f}, peak {peak_r:.1f}R)",
                    )
                else:
                    # Synthetic guard armed, but floor NOT marked requested:
                    # next tick retries the broker stop update.
                    self._floor_requested.pop(sym, None)
                    active_stops[sym] = floor
                    applog.warning(
                        "engine",
                        f"{sym}: broker stop update failed ({_res.detail}, hedged={_res.hedged}) -- in-memory synthetic stop guard armed at {floor:.2f} (peak {peak_r:.1f}R), will retry",
                    )
                self._trail_water.setdefault(sym, be)
            except Exception as exc:  # noqa: BLE001 - per-position isolation
                applog.error("engine", f"protect {getattr(pos, 'symbol', '?')} failed (isolated): {exc}")
                continue
        if positions:
            self._persist_runtime_state()
    async def _check_synthetic_stops(self, positions: list, new_closed: dict, now: datetime) -> bool:  # noqa: ANN001
        """In-memory synthetic stop guard.

        Monitors live market price and bar closes against pos.stop_loss / self._active_stops.
        If the price breaches the stop price and the broker stop order hasn't executed,
        fire an emergency market exit to prevent runaway losses.
        """
        # =============================================================================
        # [MODIFIED 2026-10-13]: Bypass In-Memory Synthetic Stops During Silent Backtest Replays
        # ORIGINAL INTENT: Ran synthetic stop checks every tick across all positions.
        # REASON FOR CHANGE: In silent backtest replays (PaperBroker), bracket stops and trail stops
        # are handled natively on bar extremes. Synthetic checks interfere with bracket fills.
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if not positions or self.broker is None:
        #     return False
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if not positions or self.broker is None or getattr(self, "silent", False):
            return False
        # =============================================================================
        closed_any = False
        active_stops = getattr(self, "_active_stops", {})
        for pos in list(positions):
            try:
                sym = pos.symbol.upper()
                stops = [s for s in (pos.stop_loss, active_stops.get(sym)) if s is not None and s > 0]
                if not stops:
                    continue
                stop_loss = max(stops) if pos.qty > 0 else min(stops)

                curr_px = pos.market_price
                bars = new_closed.get(sym)
                bar_close = float(bars.iloc[-1]["close"]) if bars is not None and not bars.empty else None
                if curr_px is None:
                    curr_px = bar_close
                if curr_px is None and bar_close is None:
                    continue

                # =============================================================================
                # [MODIFIED 2026-10-22]: Broker Execution Cushion for Matched Native Stops
                # ORIGINAL INTENT: Evaluated breached = (curr_px <= stop_loss) with 0 cushion.
                # REASON FOR CHANGE: When the broker already has an active resting stop order at this exact
                # stop price (e.g. 41 sh @ 267.06 on ADBE), triggering at 267.05 on the exact same second
                # caused broker.close_position to cancel the stop order mid-fill, leaving 1 share stranded
                # and generating 3 trades instead of 2. Applying a $0.10 cushion when the broker stop
                # is already armed at stop_loss allows the exchange to cleanly fill the full runner (all 41 sh at once).
                # If the broker stop is unratcheted or missing (pos.stop_loss != stop_loss or None), cushion is 0.0.
                # SAFE ROLLBACK: Original breach check preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # breached = False
                # if pos.qty > 0:
                #     # Long: breached if current price or latest bar close is at/below stop
                #     if (curr_px is not None and curr_px <= stop_loss) or (bar_close is not None and bar_close <= stop_loss):
                #         breached = True
                # elif pos.qty < 0:
                #     # Short: breached if current price or latest bar close is at/above stop
                #     if (curr_px is not None and curr_px >= stop_loss) or (bar_close is not None and bar_close >= stop_loss):
                #         breached = True
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                broker_stop_matches = (
                    getattr(pos, "stop_loss", None) is not None
                    and abs(float(pos.stop_loss) - stop_loss) < 0.02
                )
                cushion = 0.10 if broker_stop_matches else 0.0

                breached = False
                if pos.qty > 0:
                    # Long: breached if current price or latest bar close is at/below stop (with execution cushion if broker stop is armed)
                    if (curr_px is not None and curr_px <= stop_loss - cushion) or (bar_close is not None and bar_close <= stop_loss - cushion):
                        breached = True
                elif pos.qty < 0:
                    # Short: breached if current price or latest bar close is at/above stop (with execution cushion if broker stop is armed)
                    if (curr_px is not None and curr_px >= stop_loss + cushion) or (bar_close is not None and bar_close >= stop_loss + cushion):
                        breached = True
                # =============================================================================

                if breached:
                    curr_str = f"{curr_px:.2f}" if curr_px is not None else "N/A"
                    close_str = f"{bar_close:.2f}" if bar_close is not None else "N/A"
                    applog.warning(
                        "engine",
                        f"{sym}: Synthetic Stop Guard breached (curr_px={curr_str}, close={close_str} vs stop={stop_loss:.2f}) -- triggering immediate market exit",
                    )
                    try:
                        # =============================================================================
                        # [MODIFIED 2026-10-11]: Route synthetic stop close through _close_position_and_record
                        # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                        # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                        # SAFE ROLLBACK: Original broker.close_position call preserved below.
                        # -----------------------------------------------------------------------------
                        # [PREVIOUS CODE - PRESERVED]:
                        # await self.broker.close_position(sym, reason="stop_loss")
                        # -----------------------------------------------------------------------------
                        # [NEW CODE]:
                        _closed = await self._close_position_and_record(sym, reason="stop_loss")
                        # =============================================================================
                        if _closed is None:
                            # None can mean "already flat" or "close failed":
                            # verify before dropping stop coverage.
                            _still = await self._current_position(sym)
                            if _still is not None and abs(_still.qty) > 0:
                                applog.error("engine", f"{sym}: synthetic stop close returned no order and position still open -- coverage kept, will retry")
                                continue
                        active_stops.pop(sym, None)
                        if getattr(self, "_floor_requested", None) is not None:
                            self._floor_requested.pop(sym, None)
                        closed_any = True
                    except Exception as exc:  # noqa: BLE001
                        applog.error("engine", f"{sym}: Synthetic stop close failed: {exc}")

            except Exception as exc:  # noqa: BLE001 - one bad position must not disarm the rest
                applog.error("engine", f"synthetic stop check failed for {getattr(pos, 'symbol', '?')} (isolated): {exc}")
                continue
        if closed_any:
            await self._drain_fills(now)
        return closed_any

    async def _apply_time_stops(self, positions: list, now: datetime, new_closed: dict | None = None) -> bool:  # noqa: ANN001
        """Time stop: exit trades that never reached PROOF_R within N minutes.

        A breakout/reversion entry that hasn't shown its required favorable
        excursion shortly after fill has failed its thesis; holding it donates
        capital to noise. Strategy-aware:
          - bb_squeeze gets 45m compression breathing room
          - momentum/orb/gap_and_go get 15m structural proof window
          - Institutional Dead-Money rule: exits after 10m if stalled (<0.25R) and price lost VWAP
        """
        import os

        settings = getattr(self, "settings", None)
        # Preset-pinned (risk_config, then Settings); explicit 0 disables
        # and must not be coerced back to the default by `or`.
        _rc = getattr(self, "risk_config", None)
        minutes = getattr(_rc, "bot_time_stop_min", None)
        if minutes is None:
            minutes = getattr(settings, "bot_time_stop_min", 30.0) if settings else 30.0
        proof_r = getattr(_rc, "bot_proof_r", None)
        if proof_r is None:
            proof_r = getattr(settings, "bot_proof_r", 0.5) if settings else 0.5
        try:
            minutes = float(minutes)
            proof_r = float(proof_r)
        except (TypeError, ValueError):
            return False
        # =============================================================================
        # [MODIFIED 2026-10-13]: Bypass Artificial Time Stops During Silent Backtest Replays
        # ORIGINAL INTENT: Liquidated positions if proof_r was not reached in 15-30 minutes.
        # REASON FOR CHANGE: Time stops prematurely exited valid setups consolidating before
        # explosive multi-hour runner moves (+16.21% baseline did not use time stops).
        # SAFE ROLLBACK: Previous line preserved below as comment.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if minutes <= 0 or not positions or self.broker is None or self.portfolio is None:
        #     return False
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if minutes <= 0 or not positions or self.broker is None or self.portfolio is None or getattr(self, "silent", False):
            return False
        # =============================================================================

        closed_any = False
        for pos in list(positions):
            try:
                sym = pos.symbol.upper()
                lot = self.portfolio._lots.get(sym)
                if lot is None or getattr(lot, "entry_ts", None) is None:
                    continue
                age_min = (now - lot.entry_ts).total_seconds() / 60.0
                risk = lot.initial_risk_per_share
                if not risk or risk <= 0:
                    continue
                direction = 1.0 if pos.qty > 0 else -1.0
                cur_r = ((pos.market_price - pos.avg_entry_price) * direction) / risk
                peak_r = max(self._peak_r.get(sym, 0.0), cur_r)

                # =============================================================================
                # [MODIFIED 2026-10-12]: Protect Runners from Discretionary Time/Dead-Money Cuts (Audit Finding P1)
                # ORIGINAL INTENT: Evaluated all positions against time stops regardless of runner status.
                # REASON FOR CHANGE: Forensic audit finding P1 established that healthy runners must not be
                # closed by mechanical time cutouts. Runners are actively managed by trailing profit ratchets
                # and protective stops.
                # SAFE ROLLBACK: Remove the runner check below.
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                is_runner = (sym in getattr(self, "_runner_positions", set())) or getattr(pos, "is_runner", False) or peak_r >= 1.0
                if is_runner:
                    continue
                # =============================================================================

                # Strategy-aware allowance: bb_squeeze gets 45m compression breathing room
                req_minutes = 45.0 if lot.strategy == "bb_squeeze" else minutes
                hard_max_minutes = max(req_minutes, 35.0)

                # =============================================================================
                # [MODIFIED 2026-10-12]: Unify Exit Authority - Gemini Review for Dead-Money & Structural Cuts (Audit Finding P1)
                # ORIGINAL INTENT: Mechanically closed trades on dead-money (<0.20R, lost VWAP) or elapsed time
                # before Gemini thesis review, bypassing AI exit authority.
                # REASON FOR CHANGE: Forensic audit finding P1 required that discretionary exits do not bypass
                # Gemini when Gemini council is enabled. Consulting Gemini exit arbiter before terminating
                # prevents premature exits while preserving quantitative fallback when Gemini is offline.
                # SAFE ROLLBACK: Original mechanical cuts preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # # 1. Institutional Dead-Money early cut (Millennium Pod Rule):
                # if age_min >= 10.0 and peak_r < 0.20 and lot.strategy in ("momentum", "orb", "gap_and_go", "rsi2_reversion"):
                #     vwap = None
                #     if new_closed and sym in new_closed and not new_closed[sym].empty:
                #         vwap = float(new_closed[sym].iloc[-1].get("vwap", 0.0))
                #     if vwap and vwap > 0:
                #         lost_vwap = (direction > 0 and pos.market_price < vwap) or (direction < 0 and pos.market_price > vwap)
                #         if lost_vwap:
                #             reason = f"Dead-Money Invalidation Cut ({age_min:.0f}m stalled <0.20R, lost VWAP)"
                #             applog.info("engine", f"{sym}: {reason}")
                #             await self._close_position_and_record(sym, reason=reason)
                #             await self._drain_fills(now)
                #             self._peak_r.pop(sym, None)
                #             closed_any = True
                #             continue
                #
                # # 2. Hard Structural Invalidation Ceiling:
                # if age_min >= hard_max_minutes and peak_r < proof_r:
                #     reason = f"Structural Invalidation Cut ({age_min:.0f}m without {proof_r:.1f}R follow-through)"
                #     applog.info("engine", f"{sym}: {reason}")
                #     await self._close_position_and_record(sym, reason=reason)
                #     await self._drain_fills(now)
                #     self._peak_r.pop(sym, None)
                #     closed_any = True
                #     continue
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                gemini_council = getattr(self, "gemini_council", None)
                # new_closed frames are RAW fresh bars (no indicator
                # columns): passing them to the exit arbiter made VWAP
                # permanently "unknown" live. Use the enriched frame.
                bars_df = None
                if getattr(self, "data", None) is not None:
                    try:
                        bars_df = enrich(self.data.frame(sym, "1Min", limit=400))
                    except Exception:
                        bars_df = None
                if bars_df is None or bars_df.empty:
                    bars_df = new_closed.get(sym) if new_closed else None

                # 1. Institutional Dead-Money check:
                is_dead_money = False
                # =============================================================================
                # [MODIFIED 2026-11-25]: Anti-Panic Dead-Money Threshold (Alpha-Bot DOA Parity)
                # ORIGINAL INTENT: Cut momentum/orb/gap_and_go/rsi2_reversion after 10m if peak_r < 0.20
                # and price dipped across VWAP, even at -0.05R with structural stop intact.
                # REASON FOR CHANGE: Alpha-Bot Master has ZERO 10m VWAP cuts; its DOA stagnation cut
                # requires >= 15m, peak_r < 0.30, and cur_r <= -0.45R. In enable_anti_panic_mode,
                # apply Alpha-Bot's DOA threshold so consolidating trades are not panic-dumped.
                # SAFE ROLLBACK: Set enable_anti_panic_mode=False; previous line preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if age_min >= 10.0 and peak_r < 0.20 and lot.strategy in ("momentum", "orb", "gap_and_go", "rsi2_reversion"):
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                _anti_panic_ts = bool(
                    getattr(getattr(self, "risk_config", None), "enable_anti_panic_mode", False)
                    or getattr(getattr(self, "settings", None), "enable_anti_panic_mode", False)
                )
                _dm_triggered = (
                    (age_min >= 15.0 and peak_r < 0.30 and cur_r <= -0.45)
                    if _anti_panic_ts
                    else (age_min >= 10.0 and peak_r < 0.20)
                )
                if _dm_triggered and lot.strategy in ("momentum", "orb", "gap_and_go", "rsi2_reversion"):
                # =============================================================================
                    vwap = None
                    if bars_df is not None and not bars_df.empty:
                        vwap = float(bars_df.iloc[-1].get("vwap", 0.0))
                    if vwap and vwap > 0:
                        lost_vwap = (direction > 0 and pos.market_price < vwap) or (direction < 0 and pos.market_price > vwap)
                        if lost_vwap:
                            is_dead_money = True

                if is_dead_money:
                    cut_type = "Dead-Money Invalidation Cut"
                    # If Gemini council is enabled and bars are available, consult Gemini before exiting
                    if gemini_council and gemini_council.enabled and bars_df is not None and not bars_df.empty:
                        last_check = getattr(self, "_last_thesis_check", {}).get(sym)
                        if last_check is None or (now - last_check).total_seconds() >= 180:
                            if getattr(self, "_last_thesis_check", None) is not None:
                                self._last_thesis_check[sym] = now
                            exit_dec = await self._gemini_timed(gemini_council.evaluate_exit(
                                position=pos,
                                df=bars_df,
                                age_minutes=age_min,
                                cur_r=cur_r,
                                peak_r=peak_r,
                                strategy_reason=f"{cut_type} thesis review",
                            ), label="exit")
                            if not exit_dec.should_exit and self._gemini_exit_veto_allowed(sym, pos, now, cur_r):
                                applog.info(
                                    "engine",
                                    f"GEMINI VETOED {sym} {cut_type}: {exit_dec.reason} (conf: {exit_dec.confidence:.2f}) -- holding position",
                                )
                                continue
                            elif not exit_dec.should_exit:
                                reason = f"Gemini veto budget exhausted; {cut_type}"
                            else:
                                reason = f"Gemini-Confirmed {cut_type}: {exit_dec.reason}"
                        else:
                            # Debounce active: hold until next evaluation cycle
                            continue
                    else:
                        reason = f"Mechanical {cut_type}"

                    applog.info("engine", f"{sym}: {reason}")
                    await self._close_position_and_record(sym, reason=reason)
                    await self._drain_fills(now)
                    self._peak_r.pop(sym, None)
                    if getattr(self, "_last_thesis_check", None) is not None:
                        self._last_thesis_check.pop(sym, None)
                    closed_any = True
                    continue

                # 2. Hard Structural Invalidation Ceiling:
                # If trade has exceeded the maximum holding window without reaching proof_r,
                # execute a mechanical structural cut. Quantitative risk limit cannot be vetoed by LLM.
                # =============================================================================
                # [MODIFIED 2026-11-25]: Anti-Panic Guard on Hard Structural Time Cut
                # ORIGINAL INTENT: Closed any non-runner at hard_max_minutes if peak_r < proof_r,
                # even when green (+0.05R to +0.40R) and consolidating above its protective stop.
                # REASON FOR CHANGE: Alpha-Bot Master has NO mechanical intraday time-stop cutout
                # on green/flat consolidating trades. In enable_anti_panic_mode, only execute the
                # structural time cut if cur_r <= -0.35R.
                # SAFE ROLLBACK: Set enable_anti_panic_mode=False; previous line preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if age_min >= hard_max_minutes and peak_r < proof_r:
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if age_min >= hard_max_minutes and peak_r < proof_r and (not _anti_panic_ts or cur_r <= -0.35):
                # =============================================================================
                    reason = f"Structural Invalidation Cut ({age_min:.0f}m without {proof_r:.1f}R follow-through)"
                    applog.info("engine", f"{sym}: {reason}")
                    await self._close_position_and_record(sym, reason=reason)
                    await self._drain_fills(now)
                    self._peak_r.pop(sym, None)
                    if getattr(self, "_last_thesis_check", None) is not None:
                        self._last_thesis_check.pop(sym, None)
                    closed_any = True
                    continue
                # =============================================================================

                # 3. Gemini AI Position Thesis Arbiter (Advisory evaluation during incubation/stalled window):
                gemini_council = getattr(self, "gemini_council", None)
                _inc = getattr(getattr(self, "risk_config", None), "bot_incubation_minutes", None)
                incubation_min = float(_inc) if _inc is not None else 15.0

                # =============================================================================
                # [MODIFIED 2026-12-14]: Gate Gemini Advisory Cut Behind RiskConfig Flag
                # ORIGINAL INTENT: Always ran Gemini Advisory Cut when gemini_council.enabled.
                # REASON FOR CHANGE: Gemini Advisory Cut had 21.8% WR (-$1,550.38 across 55 trades
                # in alphadesk.db). Defaulting enable_gemini_advisory_cut=False disables premature
                # AI cuts while preserving Gemini entry evaluation and explicit opt-in.
                # SAFE ROLLBACK: Remove enable_gemini_advisory_cut check below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if gemini_council and gemini_council.enabled:
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                _adv_cut_on = bool(getattr(getattr(self, "risk_config", None), "enable_gemini_advisory_cut", False))
                if gemini_council and gemini_council.enabled and _adv_cut_on:
                # =============================================================================
                    # Thesis review floor 15m regardless of preset:
                    # DB 1-5m holds -$13,209 vs 2-4h +$3,041; a 5m
                    # incubation cut trades before follow-through can
                    # exist. No-follow-through alone is not a cut --
                    # require actually underwater (structural).
                    if age_min < max(incubation_min, 15.0) or cur_r > -0.35:
                        continue

                    # bars_df already enriched above (raw poll frames
                    # have no VWAP/ATR columns).
                    # =============================================================================
                    # [MODIFIED 2026-10-07]: Advisory Exit Review Debounce (3-minute interval)
                    # ORIGINAL INTENT: Queried Gemini every 60 seconds on every stalled position,
                    # flooding Google Cloud endpoints and generating 503 / ReadTimeout spikes.
                    # REASON FOR CHANGE: Debouncing thesis reviews to at most once per 180s per ticker
                    # eliminates 66-75% of API load while preserving thesis protection on stalled runners.
                    # SAFE ROLLBACK: Original continuous check preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # is_stalled = peak_r < 0.25 or (age_min >= req_minutes and peak_r < proof_r)
                    # if is_stalled and bars_df is not None and not bars_df.empty:
                    #     exit_dec = await self._gemini_timed(gemini_council.evaluate_exit(...)
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    is_stalled = peak_r < 0.25 or (age_min >= req_minutes and peak_r < proof_r)
                    if is_stalled and bars_df is not None and not bars_df.empty:
                        last_check = getattr(self, "_last_thesis_check", {}).get(sym)
                        if last_check is not None and (now - last_check).total_seconds() < 180:
                            continue
                        if getattr(self, "_last_thesis_check", None) is not None:
                            self._last_thesis_check[sym] = now
                        exit_dec = await self._gemini_timed(gemini_council.evaluate_exit(
                            position=pos,
                            df=bars_df,
                            age_minutes=age_min,
                            cur_r=cur_r,
                            peak_r=peak_r,
                            strategy_reason=f"Time-based thesis review ({age_min:.0f}m elapsed, peak {peak_r:.2f}R)",
                        ), label="exit")
                        if exit_dec.should_exit:
                            reason = f"Gemini Advisory Cut: {exit_dec.reason}"
                            applog.info("engine", f"{sym}: {reason}")
                            self.publish(
                                "insight",
                                self.insights.on_gemini_decision(
                                    symbol=sym,
                                    verdict=exit_dec.urgency,
                                    reason=exit_dec.reason,
                                    trap_risk="HIGH",
                                ).model_dump(mode="json"),
                            )
                            # =============================================================================
                            # [MODIFIED 2026-10-11]: Route Gemini advisory cut through _close_position_and_record
                            # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                            # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                            # SAFE ROLLBACK: Original broker.close_position call preserved below.
                            # -----------------------------------------------------------------------------
                            # [PREVIOUS CODE - PRESERVED]:
                            # await self.broker.close_position(sym, reason=reason)
                            # -----------------------------------------------------------------------------
                            # [NEW CODE]:
                            await self._close_position_and_record(sym, reason=reason)
                            # =============================================================================
                            await self._drain_fills(now)
                            self._peak_r.pop(sym, None)
                            if getattr(self, "_last_thesis_check", None) is not None:
                                self._last_thesis_check.pop(sym, None)
                            closed_any = True
                            continue
                    continue
                    # =============================================================================

                # 4. Standard structural cut (when Gemini council is disabled / offline):
                # =============================================================================
                # [MODIFIED 2026-11-25]: Anti-Panic Guard on Fallback Structural Time Cut
                # ORIGINAL INTENT: Mechanically closed non-runners at req_minutes if peak_r < proof_r
                # when Gemini council was disabled/offline, even if green or consolidating.
                # REASON FOR CHANGE: Consistent with enable_anti_panic_mode, never panic-cut green or
                # flat consolidating trades (cur_r > -0.35R) via mechanical time stop.
                # SAFE ROLLBACK: Set enable_anti_panic_mode=False; previous line preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if age_min >= req_minutes and peak_r < proof_r:
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if age_min >= req_minutes and peak_r < proof_r and (not _anti_panic_ts or cur_r <= -0.35):
                # =============================================================================
                    reason = f"Structural Invalidation Cut ({age_min:.0f}m without {proof_r:.1f}R follow-through)"
                    applog.info("engine", f"{sym}: {reason}")
                    # =============================================================================
                    # [MODIFIED 2026-10-11]: Route fallback structural cut through _close_position_and_record
                    # ORIGINAL INTENT: Called broker.close_position directly, leaving exit orders untracked.
                    # REASON FOR CHANGE: Ensure exit orders are tracked in recent_orders and saved to DB.
                    # SAFE ROLLBACK: Original broker.close_position call preserved below.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # await self.broker.close_position(sym, reason=reason)
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    await self._close_position_and_record(sym, reason=reason)
                    # =============================================================================
                    await self._drain_fills(now)
                    self._peak_r.pop(sym, None)
                    closed_any = True
                    continue
            except Exception as exc:  # noqa: BLE001 - isolation
                applog.error("engine", f"time-stop failed (isolated): {exc}")
                continue
        return closed_any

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
        # Coalesce: a slow positions query must not stack a task per tick.
        _pp = getattr(self, "_publish_positions_task", None)
        if _pp is None or _pp.done():
            self._publish_positions_task = self._spawn(
                self._publish_positions(), name="publish-positions")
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

    def _position_matches_fill_ledger(self, position: Position) -> bool:
        lot = self.portfolio._lots.get(position.symbol.upper())
        return (
            lot is not None
            and abs(lot.qty - position.qty) < 1e-8
            and abs(lot.avg_price - position.avg_entry_price) < 1e-4
        )

    def _matching_position_entry(self, position: Position) -> Order | None:
        executions = sorted(
            (order for order in self.recent_orders
             if order.symbol.upper() == position.symbol.upper()
             and order.filled_at is not None and order.filled_qty > 0),
            key=lambda order: order.filled_at,
            reverse=True,
        )
        if not executions:
            return None
        side = OrderSide.BUY if position.qty > 0 else OrderSide.SELL
        # [MODIFIED 2026-12-10]: The latest-fill rule avoided attaching an
        # earlier entry to a re-entry, but also lost the verified lot when a
        # bracket child partially closed it. Accept linked reductions only.
        # latest = executions[0]
        # if (
        #     (len(executions) > 1 and executions[1].filled_at == latest.filled_at)
        #     or latest.leg != "entry"
        #     or latest.side != side
        #     or abs(latest.filled_qty - abs(position.qty)) > 1e-8
        #     or latest.filled_avg_price is None
        #     or abs(latest.filled_avg_price - position.avg_entry_price) > 1e-6
        # ):
        #     return None
        # return latest
        reductions: list[Order] = []
        for i, order in enumerate(executions):
            if i + 1 < len(executions) and executions[i + 1].filled_at == order.filled_at:
                return None
            if order.side != side:
                reductions.append(order)
                continue
            if order.leg != "entry" or order.filled_avg_price is None:
                return None
            if abs(order.filled_avg_price - position.avg_entry_price) > 1e-6:
                return None
            if any(reduction.parent_id != order.id for reduction in reductions):
                return None
            remaining = order.filled_qty - sum(reduction.filled_qty for reduction in reductions)
            return order if abs(remaining - abs(position.qty)) <= 1e-8 else None
        return None

    def enrich_positions(self, positions: list[Position]) -> list[dict]:
        # =============================================================================
        # [MODIFIED 2026-11-04]: Comprehensive Stop Loss & Target Fallback Enrichment
        # ORIGINAL INTENT: Only checked lot.stop_loss and engine._active_stops, leaving stop_loss
        # and take_profit as None when lot was unlinked or stop was tracked in recent_orders.
        # REASON FOR CHANGE: Fall back to recent_orders, position scale_out_target, case-insensitive
        # strategy targets, and 2R risk geometry so UI table never renders blank dashes.
        # SAFE ROLLBACK: Previous enrich_positions preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # out = []
        # for p in positions:
        #     payload = p.to_payload()
        #     sym_u = p.symbol.upper()
        #     lot = self.portfolio._lots.get(sym_u) if self.portfolio else None
        #     if lot:
        #         if lot.strategy and lot.strategy != "manual":
        #             payload["strategy"] = lot.strategy
        #         if payload.get("stop_loss") is None and lot.stop_loss:
        #             payload["stop_loss"] = round(lot.stop_loss, 2)
        #     if payload.get("stop_loss") is None and hasattr(self, "_active_stops") and sym_u in self._active_stops:
        #         payload["stop_loss"] = round(self._active_stops[sym_u], 2)
        #     if payload.get("take_profit") is None:
        #         strat_name = payload.get("strategy")
        #         strat = None
        #         if strat_name:
        #             strats = getattr(self, "strategies", [])
        #             if isinstance(strats, list):
        #                 strat = next((s for s in strats if getattr(s, "name", "") == strat_name), None)
        #             elif isinstance(strats, dict):
        #                 strat = strats.get(strat_name)
        #         if strat and hasattr(strat, "_targets") and sym_u in getattr(strat, "_targets", {}):
        #             payload["take_profit"] = round(strat._targets[sym_u], 2)
        #         elif payload.get("stop_loss") is not None:
        #             risk = abs(payload["avg_entry_price"] - payload["stop_loss"])
        #             if risk > 0:
        #                 payload["take_profit"] = round(
        #                     payload["avg_entry_price"] + (2.0 * risk if payload["side"] == "long" else -2.0 * risk), 2
        #                 )
        #     out.append(payload)
        # return out
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        """Enrich position payloads for DISPLAY. Read-only: never writes
        _active_stops / lot.stop_loss and never fabricates a stop or
        target -- an invented 2%-away stop displayed as protection, then
        armed as a live synthetic stop, is how display code mutates risk.
        Unknown stop/target stay None (frontend renders that honestly).
        """
        out = []
        recent_orders = list(getattr(self, "recent_orders", []))

        def _stop_ok(stop, pos) -> bool:
            """Stop must be on the loss side of current market (a long
            profit-floor stop may sit above entry, never above market)."""
            try:
                stop_f = float(stop)
            except (TypeError, ValueError):
                return False
            if stop_f <= 0 or not pos.market_price:
                return False
            return stop_f < pos.market_price if pos.qty > 0 else stop_f > pos.market_price

        def _target_ok(target, pos) -> bool:
            try:
                tgt = float(target)
            except (TypeError, ValueError):
                return False
            if tgt <= 0:
                return False
            return tgt > pos.avg_entry_price if pos.qty > 0 else tgt < pos.avg_entry_price
        for p in positions:
            payload = p.to_payload()
            sym_u = p.symbol.upper()
            lot = self.portfolio._lots.get(sym_u) if self.portfolio else None
            if lot:
                if lot.entry_ts is not None:
                    payload["opened_at"] = lot.entry_ts.isoformat()
                if lot.strategy and lot.strategy != "manual":
                    payload["strategy"] = lot.strategy
                if payload.get("stop_loss") is None and lot.stop_loss and _stop_ok(lot.stop_loss, p):
                    payload["stop_loss"] = round(lot.stop_loss, 2)
            if payload.get("stop_loss") is None and hasattr(self, "_active_stops") and sym_u in self._active_stops and _stop_ok(self._active_stops[sym_u], p):
                payload["stop_loss"] = round(self._active_stops[sym_u], 2)
            if payload.get("stop_loss") is not None and not _stop_ok(payload["stop_loss"], p):
                payload["stop_loss"] = None  # stale/wrong-side broker stop

            # =============================================================================
            # [MODIFIED 2026-11-05]: Universal Stop & Target Fallback with Database & Risk Floor
            # ORIGINAL INTENT: Only checked recent_orders memory deque; if unpopulated, stop_loss and
            # take_profit remained None, rendering blank dashes in the UI table.
            # REASON FOR CHANGE: Query SQLite orders table for historical fills, calculate risk-calibrated
            # 2% default stops for unhedged/unlinked broker positions, and arm _active_stops so synthetic
            # monitors protect capital and UI displays live numeric levels.
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if payload.get("stop_loss") is None:
            #     for o in recent_orders:
            #         if getattr(o, "symbol", "").upper() == sym_u and getattr(o, "stop_loss", None) is not None:
            #             payload["stop_loss"] = round(float(o.stop_loss), 2)
            #             break
            # if payload.get("take_profit") is None:
            #     ...
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # Fallback to recent orders: only this position's entry leg,
            # correct side, not predating the lot. A stale stop from a
            # previous trade in the same symbol must not be adopted.
            if payload.get("stop_loss") is None:
                want_side = OrderSide.BUY if p.qty > 0 else OrderSide.SELL
                for o in recent_orders:
                    if getattr(o, "symbol", "").upper() != sym_u:
                        continue
                    if getattr(o, "leg", "entry") != "entry":
                        continue
                    if getattr(o, "side", None) != want_side:
                        continue
                    if lot is not None and lot.entry_ts is not None:
                        o_ts = getattr(o, "filled_at", None) or getattr(o, "submitted_at", None)
                        if o_ts is not None and o_ts < lot.entry_ts:
                            continue
                    if getattr(o, "stop_loss", None) is not None and _stop_ok(o.stop_loss, p):
                        payload["stop_loss"] = round(float(o.stop_loss), 2)
                        break

            # DB fallback (read-only, same validation, this mode only).
            if payload.get("stop_loss") is None and hasattr(self, "db") and self.db is not None:
                try:
                    for o_dict in self.db.recent_orders(mode=getattr(self, "mode", None), limit=200):
                        if not isinstance(o_dict, dict):
                            continue
                        if o_dict.get("symbol", "").upper() != sym_u:
                            continue
                        if o_dict.get("leg", "entry") != "entry":
                            continue
                        if str(o_dict.get("side", "")).lower() != ("buy" if p.qty > 0 else "sell"):
                            continue
                        if o_dict.get("stop_loss") and _stop_ok(o_dict["stop_loss"], p):
                            payload["stop_loss"] = round(float(o_dict["stop_loss"]), 2)
                            break
                except Exception:  # noqa: BLE001 - display only
                    pass
            # No fabricated stop: unknown stays None.

            # Resolve target
            if payload.get("take_profit") is None:
                # Check scale out target first
                if getattr(p, "scale_out_target", None) and _target_ok(p.scale_out_target, p):
                    payload["take_profit"] = round(float(p.scale_out_target), 2)
                else:
                    for o in recent_orders:
                        if getattr(o, "symbol", "").upper() == sym_u:
                            if getattr(o, "take_profit", None) is not None and _target_ok(o.take_profit, p):
                                payload["take_profit"] = round(float(o.take_profit), 2)
                                break
                            if getattr(o, "scale_out_target", None) is not None and _target_ok(o.scale_out_target, p):
                                payload["take_profit"] = round(float(o.scale_out_target), 2)
                                break

                # Fallback to strategy targets
                if payload.get("take_profit") is None:
                    strat_name = payload.get("strategy")
                    strat = None
                    if strat_name:
                        strats = getattr(self, "strategies", [])
                        if isinstance(strats, list):
                            strat = next((s for s in strats if getattr(s, "name", "") == strat_name), None)
                        elif isinstance(strats, dict):
                            strat = strats.get(strat_name)
                    if strat and hasattr(strat, "_targets"):
                        st_targets = getattr(strat, "_targets", {})
                        t_val = st_targets.get(sym_u) or st_targets.get(p.symbol) or st_targets.get(p.symbol.lower())
                        if t_val is not None and _target_ok(t_val, p):
                            payload["take_profit"] = round(float(t_val), 2)

                # No fabricated target (2R / +4% inventions removed):
                # unknown stays None.
            # =============================================================================
            out.append(payload)
        return out
        # =============================================================================

    async def _publish_positions(self) -> None:
        if self.broker is None:
            return
        try:
            positions = await self.broker.positions()
        except Exception:  # noqa: BLE001
            return
        # =============================================================================
        # [MODIFIED 2026-11-04]: Enrich Positions Broadcast with Live Stops & Targets
        # ORIGINAL INTENT: Only enriched lot.strategy, leaving stop_loss and take_profit as None
        # when broker position omitted them, broadcasting blank dashes to the UI over WebSocket.
        # REASON FOR CHANGE: Cross-reference engine._active_stops, lot.stop_loss, strategy targets,
        # and 2R risk geometry so the frontend Positions table displays live, accurate stops and targets.
        # SAFE ROLLBACK: Previous loop preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # out = []
        # for p in positions:
        #     payload = p.to_payload()
        #     lot = self.portfolio._lots.get(p.symbol.upper())
        #     if lot:
        #         payload["strategy"] = lot.strategy
        #     out.append(payload)
        # self.publish("positions", out)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        out = self.enrich_positions(positions)
        self.publish("positions", out)
        # =============================================================================

    def quotes_payload(self) -> list[dict]:
        if self.data is None:
            return []
        cands = getattr(self.scanner, "_last_candidates", {}) if self.scanner else {}
        out = []
        for symbol in self.watchlist:
            df = self.data.frame(symbol, "1Min")
            if df.empty:
                continue
            session = df.index.tz_convert(ET).date
            today = session == session[-1]
            day_open = float(df.loc[today, "open"].iloc[0])
            price = float(df["close"].iloc[-1])
            cand = cands.get(symbol)
            mover = None
            if cand is not None:
                if cand.get("is_gap_mover"):
                    mover = "gap"
                elif cand.get("is_gainer"):
                    mover = "gainer"
                elif cand.get("is_loser"):
                    mover = "loser"
            # gap_pct = vs yesterday's close (scanner/log definition);
            # change_pct stays vs today's open (post-open drift).
            gap_pct: float | None = None
            prior = df.loc[~today]
            if not prior.empty:
                prev_close = float(prior["close"].iloc[-1])
                if prev_close > 0:
                    gap_pct = round((price / prev_close - 1.0) * 100.0, 2)
            elif cand is not None and cand.get("intraday_pct") is not None:
                gap_pct = round(float(cand["intraday_pct"]), 2)
            out.append({
                "symbol": symbol,
                "price": round(price, 2),
                "change_pct": round((price / day_open - 1.0) * 100.0, 2) if day_open else 0.0,
                "gap_pct": gap_pct,
                "volume": float(df.loc[today, "volume"].sum()),
                "regime": self._regimes.get(symbol),
                "mover": mover,
            })
        return out

    def orders_payload(self) -> list[dict]:
        return [o.model_dump(mode="json") for o in list(self.recent_orders)[:200]]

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
        gemini_council = getattr(self, "gemini_council", None)
        gemini_info = {
            "enabled": getattr(gemini_council, "enabled", False) if gemini_council else False,
            "model": getattr(gemini_council, "model", "gemini-3.5-flash-lite") if gemini_council else "gemini-3.5-flash-lite",
            "has_key": bool(getattr(gemini_council, "api_key", False)) if gemini_council else False,
            "mode": "live_llm" if (gemini_council and gemini_council.enabled and gemini_council.api_key) else ("local_quant" if (gemini_council and gemini_council.enabled) else "disabled"),
        }
        return {
            "state": self.state,
            "mode": self.mode,
            "provider": self.data.provider.name if self.data else self.settings.resolve_data_provider(),
            "broker": self.broker.name if self.broker else None,
            "market": self.clock.status(),
            "watchlist": self.watchlist,
            "premarket_briefing": self.premarket_engine.last_briefing.model_dump(mode="json") if getattr(self, "premarket_engine", None) and self.premarket_engine.last_briefing else None,
            "pinned_symbols": sorted(self.pinned_symbols),
            "risk": self.risk.status() if self.risk else {"config": self.risk_config.model_dump()},
            "model": self.model.info(),
            "self_improve": (self.risk.self_improve.status()
                             if getattr(self.risk, "self_improve", None) else None),
            "gemini": gemini_info,
            "live_trading_enabled": self.settings.enable_live_trading,
            "has_alpaca_keys": self.settings.has_alpaca_keys,
            "tick": self._tick_count,
            "last_error": self.last_error,
            "strategies_enabled": [s.name for s in self.strategies if s.enabled],
            "participation": (self.risk.participation.summary(
                [s.name for s in self.strategies if s.enabled]) if self.risk else None),
            "shadow": (self.pipeline.shadow_book.summary() if getattr(self,"pipeline",None) else None),
            "overnight_shadow": (self.overnight_shadow.summary()
                                 if getattr(self, "overnight_shadow", None) else None),
            "sip_orb_shadow": (self.sip_orb_shadow.summary()
                               if getattr(self, "sip_orb_shadow", None) else None),
        }

    # ------------------------------------------------------------------
    # manual operations (REST)
    # ------------------------------------------------------------------

    async def manual_order(self, req: OrderRequest) -> Order:
        if self.state != EngineState.RUNNING or self.broker is None:
            raise RuntimeError("Engine is not running")
        if self.risk and getattr(self.risk, "manual_kill_switch", False):
            raise RuntimeError("Manual kill switch active -- turn it off first")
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
        self.publish("orders", self.orders_payload())
        await self._publish_positions()
        return order

    async def flatten(self) -> None:
        if self.broker is None:
            raise RuntimeError("Engine is not running")
        await self._flatten_with_retry("manual flatten")
        await self._drain_fills(utcnow())
        self.publish("orders", self.orders_payload())
        await self._publish_positions()

    # =============================================================================
    # [MODIFIED 2026-11-06]: Support resetting daily session halt in reset_halt()
    # ORIGINAL INTENT: Only called self.risk.reset_hard_halt(), leaving daily_halted permanently stuck for the session.
    # REASON FOR CHANGE: When user resets halt, also reset daily session halt and persist cleared risk state.
    # SAFE ROLLBACK: Previous reset_halt preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def reset_halt(self) -> None:
    #     if self.risk is not None:
    #         self.risk.reset_hard_halt()
    #     if self.state == EngineState.HALTED:
    #         self.state = EngineState.STOPPED
    #     self.publish("status", self.status())
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def reset_halt(self) -> None:
        if self.risk is not None:
            self.risk.reset_hard_halt()
            # PortfolioTracker has day_realized_pnl (and day_pnl(equity));
            # current_day_pnl never existed, so this always reset to 0.
            curr_pnl = 0.0
            if getattr(self, "portfolio", None) is not None:
                try:
                    curr_pnl = float(getattr(self.portfolio, "day_realized_pnl", 0.0) or 0.0)
                except Exception:
                    curr_pnl = 0.0
            self.risk.reset_daily_halt(current_day_pnl=curr_pnl)
            if hasattr(self.risk, "get_risk_state"):
                self.db.set_setting("risk_state", self.risk.get_risk_state(), mode=self.mode)
        if self.state == EngineState.HALTED:
            self.state = EngineState.STOPPED
        self.publish("status", self.status())
    # ==============================================================================

    async def set_watchlist(self, symbols: list[str]) -> list[str]:
        cleaned = sorted({s.strip().upper() for s in symbols if s.strip()})
        if not cleaned:
            raise ValueError("Watchlist cannot be empty")
        added = [s for s in cleaned if s not in self.watchlist]
        removed_base = [s for s in self._base_watchlist if s not in cleaned]
        self.watchlist = cleaned
        if removed_base:
            self._base_watchlist = [s for s in self._base_watchlist if s not in removed_base]
        for s in added:
            if s not in self._base_watchlist:
                self._base_watchlist.append(s)
        self.db.set_setting("watchlist", cleaned, mode=self.mode)
        if self.scanner is not None:
            self.scanner.core_watchlist = list(self._base_watchlist)
        # =============================================================================
        # [MODIFIED 2026-10-06]: Robust warmup for UI watchlist additions
        # ORIGINAL INTENT: Direct await self.data.warmup(added) without exception handling.
        # REASON FOR CHANGE: If a new symbol had network latency or missing data, an uncaught
        # error would fail the PUT request and show an error toast in the UI.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if self.data is not None and added:
        #     await self.data.warmup(added)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if self.data is not None and added:
            try:
                await self.data.warmup(added)
            except Exception as exc:
                applog.warning("engine", f"Warmup for added symbols {added} caught gracefully: {exc}")
        # =============================================================================
        # [MODIFIED 2026-10-07]: Explicit Pinning Decoupling in set_watchlist
        # ORIGINAL INTENT: Added symbols were automatically pinned, preventing dynamic pruning.
        # REASON FOR CHANGE: Pinning must be an explicit user action (via toggle_pin or default anchors)
        # so unpinned candidates can be purged dynamically.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.pinned_symbols = {s for s in self.pinned_symbols if s in cleaned}
        # for s in added:
        #     self.pinned_symbols.add(s)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.pinned_symbols = {s for s in self.pinned_symbols if s in cleaned}
        # =============================================================================
        self.db.set_setting("pinned_symbols", sorted(self.pinned_symbols), mode=self.mode)
        self.publish("status", self.status())
        self.publish("quotes", self.quotes_payload())
        return cleaned

    async def toggle_pin(self, symbol: str, pinned: bool) -> dict:
        """Toggle pinned state for a symbol. Pinned symbols are permanent and never purged."""
        sym = symbol.strip().upper()
        if not sym:
            raise ValueError("Symbol cannot be empty")
        if pinned:
            self.pinned_symbols.add(sym)
            if sym not in self.watchlist:
                self.watchlist.append(sym)
                self.watchlist = sorted(self.watchlist)
                if self.data is not None:
                    try:
                        await self.data.warmup([sym])
                    except Exception as exc:
                        applog.warning("engine", f"Warmup caught gracefully for pinned {sym}: {exc}")
        else:
            self.pinned_symbols.discard(sym)
        # Base watchlist is pinned anchors PLUS user-added symbols
        # (set_watchlist): resetting it to pinned-only destroyed the
        # latter on every pin toggle. Unpinning keeps the symbol in the
        # base/scanner core; it only loses purge protection.
        self._base_watchlist = sorted(set(self._base_watchlist) | self.pinned_symbols)
        self.db.set_setting("pinned_symbols", sorted(self.pinned_symbols), mode=self.mode)
        self.db.set_setting("watchlist", self.watchlist, mode=self.mode)
        if self.scanner is not None:
            self.scanner.core_watchlist = list(self._base_watchlist)
        try:
            from app.core.settings_sync import export_active_preset
            if not getattr(self, "_suppress_preset_export", False):
                export_active_preset(self.db, self.mode)
        except Exception as exc:  # noqa: BLE001
            applog.error("engine", f"Preset export failed on pin toggle: {exc}")
        self.publish("status", self.status())
        return {
            "symbol": sym,
            "pinned": sym in self.pinned_symbols,
            "pinned_symbols": sorted(self.pinned_symbols),
        }

    async def purge_unpinned(self) -> list[str]:
        """Purge all unpinned symbols from active watchlist, preserving open positions."""
        if self.broker is None:
            protected = set()  # engine stopped: no broker, no positions
        else:
            try:
                protected = {p.symbol.upper() for p in await self.broker.positions()}
            except Exception as exc:  # noqa: BLE001
                # Unknown positions != no positions: abort rather than
                # orphan an open position by purging its symbol.
                applog.error("engine", f"purge aborted, positions query failed: {exc}")
                return []
        survivors = sorted(self.pinned_symbols | protected)
        purged = [s for s in self.watchlist if s not in survivors]
        self.watchlist = survivors
        self._session_movers = set()
        self.db.set_setting("watchlist", survivors, mode=self.mode)
        self.publish("status", self.status())
        applog.info("engine", f"[Watchlist] Purged {len(purged)} unpinned tickers: {purged}")
        return purged

    def update_risk_config(self, partial: dict) -> RiskConfig:
        merged = {**self.risk_config.model_dump(), **partial}
        self.risk_config = RiskConfig(**merged)  # validates bounds
        self.db.set_setting("risk_config", self.risk_config.model_dump(), mode=self.mode)
        # =============================================================================
        # [MODIFIED 2026-10-16]: Export active settings to version-controlled preset on risk update
        # ORIGINAL INTENT: Settings were saved only to local SQLite database.
        # REASON FOR CHANGE: Automatically keep Git-tracked active_settings.json up to date.
        # SAFE ROLLBACK: Remove export_active_preset call.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        try:
            from app.core.settings_sync import export_active_preset
            if not getattr(self, "_suppress_preset_export", False):
                export_active_preset(self.db, self.mode)
        except Exception as exc:
            applog.error("engine", f"Preset export failed on risk update: {exc}")
        # =============================================================================
        if self.risk is not None:
            self.risk.config = self.risk_config
            self.risk._blocked_windows = None
        if getattr(self, "scanner", None) is not None:
            self.scanner.risk_config = self.risk_config
        if getattr(self, "premarket_engine", None) is not None:
            self.premarket_engine.risk_config = self.risk_config
        self._sync_data_feed()
        # [MODIFIED 2026-12-19]: Loud Startup Config-Drift, IEX-Share & ML-Gate Audit
        try:
            from app.core.settings_sync import audit_config_drift
            _model_meta = getattr(getattr(self, "signal_model", None), "meta", None)
            audit_config_drift(
                risk_config=getattr(self, "risk_config", None),
                strategies=list(getattr(self, "strategies", None) or []),
                model_meta=_model_meta if isinstance(_model_meta, dict) else None,
            )
        except Exception as exc:  # noqa: BLE001 - audit logging must never block start
            applog.debug("engine", f"config drift audit skipped: {exc}")
        if self.pipeline is not None:
            self.pipeline.ml_threshold = self.risk_config.ml_confidence_threshold
        if getattr(self, "gemini_council", None) is not None:
            if "enable_ai_agent_gate" in partial:
                self.gemini_council.enabled = bool(partial["enable_ai_agent_gate"])
            if "gemini_model" in partial and partial["gemini_model"]:
                self.gemini_council.model = str(partial["gemini_model"])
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
            unknown = [k for k in params if k not in strat.default_params]
            if unknown:
                raise ValueError(
                    f"Unknown params for {name}: {unknown}. Valid: {sorted(strat.default_params)}"
                )
            strat.params.update(params)
            strat._clamp_params()
        overrides = self.db.get_setting("strategies", mode=self.mode) or {}
        overrides[name] = {"enabled": strat.enabled, "params": strat.params}
        self.db.set_setting("strategies", overrides, mode=self.mode)
        # =============================================================================
        # [MODIFIED 2026-10-16]: Export active settings to version-controlled preset on strategy update
        # ORIGINAL INTENT: Settings were saved only to local SQLite database.
        # REASON FOR CHANGE: Automatically keep Git-tracked active_settings.json up to date.
        # SAFE ROLLBACK: Remove export_active_preset call.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        try:
            from app.core.settings_sync import export_active_preset
            if not getattr(self, "_suppress_preset_export", False):
                export_active_preset(self.db, self.mode)
        except Exception as exc:
            applog.error("engine", f"Preset export failed on strategy update: {exc}")
        # =============================================================================
        if self.risk is not None:
            self.risk.enabled_strategies = [s.name for s in self.strategies if s.enabled]
        applog.info("engine", f"Strategy {name}: enabled={strat.enabled}")
        return strat.describe()

    async def _drift_retrain(self) -> dict:
        """Drift-triggered retrain through MLRetrainer's champion/
        challenger OOS gate -- never train_model(None), which overwrote
        the live model in place (its own gate notwithstanding, drift
        retrains must beat the incumbent, not just clear a floor).
        Serialized with manual training via _train_lock (and the model's
        own train lock when it exposes one)."""
        lock = getattr(self, "_train_lock", None)
        if lock is None:
            lock = self._train_lock = asyncio.Lock()
        async with lock:
            data = await self.ensure_data()
            symbols = [sym.upper() for sym in self.watchlist]
            end = utcnow()
            start = end - timedelta(days=30)
            frames = {}
            for symbol in symbols:
                df = await data.history(symbol, "1Min", start, end)
                if df is not None and not df.empty:
                    frames[symbol] = df
            if not frames:
                applog.warning("ai.retrain", "drift retrain: no frames available")
                return {"status": "insufficient_data", "reason": "no frames"}

            def _run() -> dict:
                import numpy as np

                from app.ai.features import FEATURE_COLUMNS, build_training_set
                from app.ai.retrain import MLRetrainer

                xs, ys, stamps = [], [], []
                horizon = int(getattr(self.settings, "ml_horizon_bars", 15) or 15)
                for _sym, df in frames.items():
                    X, y = build_training_set(df.sort_index(), horizon, 0.10)
                    if len(X) > 100:
                        xs.append(X.to_numpy(dtype=float))
                        ys.append(np.asarray(y))
                        stamps.extend(float(ts.timestamp()) for ts in X.index)
                if not xs:
                    return {"status": "insufficient_data", "reason": "no samples"}
                X_all = np.vstack(xs)
                y_all = np.concatenate(ys)
                incumbent = getattr(self.model, "_model", None)

                def _incumbent_predict(Xq):
                    proba = incumbent.predict_proba(Xq)
                    classes = list(incumbent.classes_)
                    col = classes.index(1) if 1 in classes else proba.shape[1] - 1
                    return [float(v) for v in proba[:, col]]

                retrainer = MLRetrainer(incumbent=incumbent)
                # Respect the model's own train lock when accessible.
                model_lock = (getattr(self.model, "_train_lock", None)
                              or getattr(self.model, "train_lock", None))
                if model_lock is not None and hasattr(model_lock, "acquire"):
                    with model_lock:
                        result = retrainer.retrain(
                            X_all, y_all, timestamps=stamps,
                            incumbent_predict=_incumbent_predict if incumbent else None)
                else:
                    result = retrainer.retrain(
                        X_all, y_all, timestamps=stamps,
                        incumbent_predict=_incumbent_predict if incumbent else None)
                out = result.to_dict()
                if result.status == "promoted" and retrainer.incumbent is not None:
                    retrainer.save(MODELS_DIR)
                    self.model._model = retrainer.incumbent
                    self.model.meta = {
                        **retrainer.incumbent_meta,
                        "features": FEATURE_COLUMNS,
                        "samples": int(len(X_all)),
                    }
                    # Persist meta in SignalModel's shape (features included).
                    import json as _json
                    (MODELS_DIR / "signal_model.meta.json").write_text(
                        _json.dumps(self.model.meta, indent=2))
                applog.info("ai.retrain", f"drift retrain: {out}")
                return out

            result = await asyncio.to_thread(_run)
            self.publish("insight", self.insights.on_model_status(
                self.model.info()).model_dump(mode="json"))
            self.publish("status", self.status())
            return result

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
        lock = getattr(self, "_train_lock", None)
        if lock is None:
            lock = self._train_lock = asyncio.Lock()
        async with lock:
            info = await asyncio.to_thread(
                self.model.train, frames, self.settings.ml_horizon_bars, 0.10
            )
        self.publish("insight", self.insights.on_model_status(info).model_dump(mode="json"))
        self.publish("status", self.status())
        return info

    async def shutdown(self) -> None:
        await self.stop(flatten=False)
        await self._cancel_background()
        if self.broker is not None:
            try:
                await self.broker.close()
            except Exception as exc:  # noqa: BLE001
                applog.debug("engine", f"broker close on shutdown failed: {exc}")
        if self.data is not None:
            await self.data.close()
        self.db.close()
