"""Core domain models shared across the engine, brokers, strategies and API.

Pydantic models double as the wire format for the REST/WebSocket layer, so
the frontend consumes exactly what the engine produces.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid.uuid4().hex


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(StrEnum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"


class SignalAction(StrEnum):
    ENTER_LONG = "enter_long"
    ENTER_SHORT = "enter_short"
    EXIT = "exit"
    SCALE_OUT_HALF = "scale_out_half"


class Regime(StrEnum):
    TREND_UP = "trend_up"
    TREND_DOWN = "trend_down"
    RANGE = "range"
    VOLATILE = "volatile"


class Signal(BaseModel):
    """A trading intent produced by a strategy, before AI gating and risk sizing."""

    symbol: str
    action: SignalAction
    confidence: float = Field(ge=0.0, le=1.0)
    strategy: str = "manual"
    reason: str = ""
    price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    scale_out_target: float | None = None
    trail_stop_dist: float | None = None  # ATR-based distance to trail stop by
    omit_take_profit: bool = False
    ts: datetime = Field(default_factory=utcnow)
    # Enriched by the AI signal pipeline:
    ml_probability: float | None = None
    ml_gate_decision: str | None = None
    regime: Regime | None = None
    score: float | None = None
    # =============================================================================
    # [MODIFIED 2026-10-07]: Enrich Signal with Gemini Size Multiplier
    # ORIGINAL INTENT: Signal carried ai_verdict, ai_confidence, ai_reason, and ai_trap_risk.
    # REASON FOR CHANGE: Expose ai_size_multiplier (1.0 for full conviction, 0.5 for de-risked trades)
    # to RiskManager.evaluate_entry() for dynamic position sizing.
    # SAFE ROLLBACK: Original attribute list preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ai_verdict: str | None = None
    # ai_confidence: float | None = None
    # ai_reason: str | None = None
    # ai_trap_risk: str | None = None
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    ai_verdict: str | None = None
    ai_confidence: float | None = None
    ai_reason: str | None = None
    ai_trap_risk: str | None = None
    ai_size_multiplier: float | None = None
    # Decision telemetry (2026-12-11): persisted on orders/trades so AI/ML
    # attribution and expectancy learning are measurable, not NULL.
    quality_multiplier: float | None = None
    eff_quality: float | None = None  # selection eff-quality at entry (telemetry)
    predicted_peak: float | None = None
    # No-halt dynamic sizing (2026-12-11): engine gates that used to block
    # an entry (regime quarantine, midday chop, correlated-entry governor,
    # failed-ticker quarantine) now scale size through this multiplier
    # instead. 1.0 = full size; risk manager clamps to (0, 1].
    dynamic_size_multiplier: float = 1.0
    # Execution-safety metadata propagated from scanner/quote (2026-12-11 sweep B).
    # None = unknown (never treated as permission or as a ban by itself).
    bid: float | None = None
    ask: float | None = None
    shortable: bool | None = None
    easy_to_borrow: bool | None = None
    # =============================================================================


class OrderRequest(BaseModel):
    """A risk-approved instruction handed to a broker."""

    # A capped entry is approved only at this limit with its original stop.
    fixed_stop_budget: bool = False
    entry_ttl_seconds: int = Field(0, ge=0)
    symbol: str
    side: OrderSide
    qty: float = Field(gt=0)
    order_type: OrderType = OrderType.MARKET
    limit_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    scale_out_target: float | None = None
    trail_stop_dist: float | None = None  # ATR-based trailing stop distance
    client_order_id: str = Field(default_factory=new_id)
    strategy: str = "manual"
    reason: str = ""
    # Additive/defaulted: brokers that support TIF map this through;
    # brokers that ignore it keep day-order behavior. Kept (not removed)
    # so order payloads/DB rows round-trip; validate at the broker edge.
    time_in_force: str = "day"
    ai_verdict: str | None = None
    ai_confidence: float | None = None
    ai_reason: str | None = None
    ml_probability: float | None = None
    quality_multiplier: float | None = None
    eff_quality: float | None = None  # selection eff-quality at entry (telemetry)
    predicted_peak: float | None = None
    vol_z: float | None = None
    ext_vwap_atr: float | None = None
    features: dict[str, float] = Field(default_factory=dict)
    decay: float | None = None


class Order(BaseModel):
    entry_ttl_seconds: int = Field(0, ge=0)
    id: str = Field(default_factory=new_id)
    client_order_id: str = ""
    symbol: str
    side: OrderSide
    qty: float
    order_type: OrderType
    limit_price: float | None = None
    status: OrderStatus = OrderStatus.PENDING
    filled_qty: float = 0.0
    filled_avg_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    scale_out_target: float | None = None
    trail_stop_dist: float | None = None  # ATR-based trailing stop distance
    strategy: str = "manual"
    reason: str = ""
    submitted_at: datetime = Field(default_factory=utcnow)
    filled_at: datetime | None = None
    # Distinguishes entries from bracket children in the paper simulator
    parent_id: str | None = None
    leg: str = "entry"  # entry | stop | target | exit
    ai_verdict: str | None = None
    ai_confidence: float | None = None
    ai_reason: str | None = None
    ml_probability: float | None = None
    quality_multiplier: float | None = None
    eff_quality: float | None = None  # selection eff-quality at entry (telemetry)
    # =============================================================================
    # [MODIFIED 2026-12-19]: Add Entry-Feature Telemetry Fields to Order
    # ORIGINAL INTENT: OrderRequest and TradeRecord declared vol_z/ext_vwap_atr/features/decay,
    # while Order omitted them — silently dropping telemetry at broker.submit() and fill time.
    # REASON FOR CHANGE: Ensure Order carries entry context through recent_orders and DB JSON.
    # SAFE ROLLBACK: Remove the 4 additive defaulted fields below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # predicted_peak: float | None = None
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    predicted_peak: float | None = None
    vol_z: float | None = None
    ext_vwap_atr: float | None = None
    features: dict[str, float] = Field(default_factory=dict)
    decay: float | None = None
    # =============================================================================


class Position(BaseModel):
    symbol: str
    qty: float  # positive = long, negative = short
    avg_entry_price: float
    market_price: float
    initial_qty: float | None = None  # signed qty at open; None when restored/unknown
    stop_loss: float | None = None
    take_profit: float | None = None
    scale_out_target: float | None = None
    trail_stop_dist: float | None = None  # if set, stop ratchets up by this distance
    trail_high: float | None = None       # high watermark for the trailing stop
    # =============================================================================
    # [MODIFIED 2026-10-12]: Initial Risk per Share Tracking for Dynamic Ratchets
    # ORIGINAL INTENT: Position only tracked trail_stop_dist without preserving initial 1R risk.
    # REASON FOR CHANGE: Tracking initial_risk allows PaperBroker and TradingEngine to calculate
    # exact R multiples (gain_r = gain / initial_risk) for breakeven and profit locking.
    # SAFE ROLLBACK: Remove initial_risk field below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    initial_risk: float | None = None
    # =============================================================================
    # [MODIFIED 2026-11-11]: Add partial_exit_hit field to Position (R1)
    # ORIGINAL INTENT: Position tracked initial_risk, stop_loss, and quantities without an
    # explicit flag indicating whether a partial exit / bank rung had already been executed.
    # REASON FOR CHANGE: Expose partial_exit_hit so that trades with executed partial banks
    # are recognized as runners by _protect_open_winners and granted 1.5R breathing room.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # strategy: str = "manual"
    # opened_at: datetime = Field(default_factory=utcnow)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    partial_exit_hit: bool = False
    strategy: str = "manual"
    opened_at: datetime = Field(default_factory=utcnow)
    # =============================================================================

    @property
    def side(self) -> str:
        return "long" if self.qty >= 0 else "short"

    @property
    def market_value(self) -> float:
        return self.qty * self.market_price

    @property
    def unrealized_pnl(self) -> float:
        return (self.market_price - self.avg_entry_price) * self.qty

    @property
    def unrealized_pnl_pct(self) -> float:
        basis = abs(self.qty) * self.avg_entry_price
        return (self.unrealized_pnl / basis * 100.0) if basis else 0.0

    def to_payload(self) -> dict:
        d = self.model_dump(mode="json")
        d.update(
            side=self.side,
            market_value=round(self.market_value, 2),
            unrealized_pnl=round(self.unrealized_pnl, 2),
            unrealized_pnl_pct=round(self.unrealized_pnl_pct, 3),
        )
        return d


class TradeRecord(BaseModel):
    """A closed round trip."""

    # =============================================================================
    # [MODIFIED 2026-10-11]: Add initial_risk_per_share and peak_r to TradeRecord
    # ORIGINAL INTENT: TradeRecord stored r_multiple, pnl, and exit_reason, but lacked
    # the underlying immutable initial dollar risk per share and maximum favorable peak R.
    # REASON FOR CHANGE: Forensic database audit proved trades could not verify if exit R
    # was calculated against original entry stop vs trailed stop. Storing initial_risk_per_share
    # and peak_r provides immutable auditability for every closed trade.
    # SAFE ROLLBACK: Original TradeRecord fields preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # id: str = Field(default_factory=new_id)
    # symbol: str
    # side: str  # long | short
    # qty: float
    # entry_price: float
    # exit_price: float
    # entry_at: datetime
    # exit_at: datetime
    # pnl: float
    # pnl_pct: float
    # r_multiple: float | None = None
    # strategy: str = "manual"
    # exit_reason: str = ""
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    id: str = Field(default_factory=new_id)
    symbol: str
    side: str  # long | short
    qty: float
    entry_price: float
    exit_price: float
    entry_at: datetime
    exit_at: datetime
    pnl: float
    pnl_pct: float
    r_multiple: float | None = None
    initial_risk_per_share: float | None = None
    # Older ledger rows predate broker order provenance.
    exit_order_id: str | None = None
    peak_r: float | None = None
    strategy: str = "manual"
    exit_reason: str = ""
    # Decision/excursion telemetry (additive; old payloads load with None)
    ai_verdict: str | None = None
    ai_confidence: float | None = None
    ml_probability: float | None = None
    quality_multiplier: float | None = None
    eff_quality: float | None = None  # selection eff-quality at entry (telemetry)
    predicted_peak: float | None = None
    mfe_r: float | None = None
    mae_r: float | None = None
    capture_ratio: float | None = None
    # Entry-context features for expectancy/ML attribution (additive;
    # old payloads load with None / empty). vol_z = entry volume z-score,
    # ext_vwap_atr = entry extension from VWAP in ATR units.
    vol_z: float | None = None
    ext_vwap_atr: float | None = None
    features: dict[str, float] = Field(default_factory=dict)
    decay: float | None = None
    episode_complete: bool | None = None  # None = unknown; tracker sets True/False
    # =============================================================================


# =============================================================================
# [MODIFIED 2026-10-23]: Add last_equity to AccountSnapshot for precise session baseline
# ORIGINAL INTENT: AccountSnapshot only held equity, cash, buying_power, and ts.
# REASON FOR CHANGE: Engine had to estimate session start equity from midnight DB snapshots,
# causing overnight fee/financing divergence against broker settlement. Persisting last_equity
# aligns AlphaDesk day P&L with broker statements to the exact penny.
# SAFE ROLLBACK: Original AccountSnapshot definition preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# class AccountSnapshot(BaseModel):
#     equity: float
#     cash: float
#     buying_power: float
#     ts: datetime = Field(default_factory=utcnow)
# -----------------------------------------------------------------------------
# [NEW CODE]:
class AccountSnapshot(BaseModel):
    equity: float
    cash: float
    buying_power: float
    last_equity: float | None = None
    ts: datetime = Field(default_factory=utcnow)
# =============================================================================


class Quote(BaseModel):
    symbol: str
    price: float
    change_pct: float = 0.0
    volume: float = 0.0
    bid: float | None = None
    ask: float | None = None
    ts: datetime = Field(default_factory=utcnow)

    @property
    def spread(self) -> float | None:
        if self.bid is None or self.ask is None or self.bid <= 0 or self.ask < self.bid:
            return None
        return self.ask - self.bid

    @property
    def spread_pct(self) -> float | None:
        sp = self.spread
        mid = ((self.bid or 0) + (self.ask or 0)) / 2.0
        return (sp / mid * 100.0) if sp is not None and mid > 0 else None


class InsightItem(BaseModel):
    id: str = Field(default_factory=new_id)
    ts: datetime = Field(default_factory=utcnow)
    kind: str  # regime | signal | risk | performance | model | narrative
    title: str
    detail: str
    symbol: str | None = None
    severity: str = "info"  # info | success | warning | danger


class EngineState(StrEnum):
    STOPPED = "stopped"
    RUNNING = "running"
    HALTED = "halted"  # kill switch tripped; manual reset required
