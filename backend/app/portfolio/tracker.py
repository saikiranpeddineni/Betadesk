"""Portfolio tracker.

Consumes broker fills, maintains an entry ledger, emits closed TradeRecords,
and tracks the equity curve plus session statistics (day P&L, peak equity,
day-trade count). Broker-agnostic: works identically for the paper simulator,
Alpaca, and the backtester.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime

from app.brokers.base import Fill
from app.core.domain import OrderSide, TradeRecord
from app.core.logging import applog


@dataclass
class _OpenLot:
    qty: float  # signed: + long, - short
    avg_price: float
    entry_ts: datetime
    strategy: str
    stop_loss: float | None = None
    initial_risk_per_share: float | None = None
    peak_r: float = 0.0
    mae_r: float = 0.0
    telemetry: dict = field(default_factory=dict)
    entry_commission: float = 0.0
    entry_order_id: str | None = None
    initial_qty: float | None = None   # signed qty at episode open (adds accumulate)
    trail_high: float | None = None    # favorable watermark (low for shorts)
    partial_exit_hit: bool = False


@dataclass
class PortfolioTracker:
    max_curve_points: int = 5000

    realized_pnl: float = 0.0
    day_realized_pnl: float = 0.0
    session_date: date | None = None
    session_start_equity: float | None = None
# =============================================================================
# [MODIFIED 2026-10-14]: Track session_peak_equity and reset at roll_session (P0-7 / Finding 5.1)
# ORIGINAL INTENT: Only tracked all-time peak_equity which never reset per session,
# causing normal pullbacks after multi-day green runs to trip max_drawdown_pct and lock the bot.
# REASON FOR CHANGE: Tracking session_peak_equity isolates intraday drawdown from multi-day
# historical highs, preventing false hard-halts while preserving all-time peak for reporting.
# SAFE ROLLBACK: Original definitions preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
#     peak_equity: float = 0.0
#     day_trades_today: int = 0
#
#     trades: list[TradeRecord] = field(default_factory=list)
#     equity_curve: list[tuple[datetime, float]] = field(default_factory=list)
#     _lots: dict[str, _OpenLot] = field(default_factory=dict)
#
#     # ---- session lifecycle ----
#
#     def roll_session(self, session: date, equity: float) -> bool:
#         """Start a new trading session; returns True when the date changed."""
#         if self.session_date == session:
#             return False
#         self.session_date = session
#         self.session_start_equity = equity
#         self.day_realized_pnl = 0.0
#         self.day_trades_today = 0
#         return True
#
#     def mark_equity(self, equity: float, ts: datetime) -> None:
#         self.peak_equity = max(self.peak_equity, equity)
# -----------------------------------------------------------------------------
# [NEW CODE]:
    peak_equity: float = 0.0
    session_peak_equity: float = 0.0
    day_trades_today: int = 0

    trades: list[TradeRecord] = field(default_factory=list)
    equity_curve: list[tuple[datetime, float]] = field(default_factory=list)
    _lots: dict[str, _OpenLot] = field(default_factory=dict)

    # ---- session lifecycle ----

    def roll_session(self, session: date, equity: float) -> bool:
        """Start a new trading session; returns True when the date changed."""
        if self.session_date == session:
            return False
        self.session_date = session
        self.session_start_equity = equity
        self.session_peak_equity = equity
        self.day_realized_pnl = 0.0
        self.day_trades_today = 0
        return True

    def mark_equity(self, equity: float, ts: datetime) -> None:
        try:
            equity = float(equity)
        except (TypeError, ValueError):
            return
        if not math.isfinite(equity) or equity <= 0:
            return  # NaN equity must not pollute curve/peaks
        self.peak_equity = max(self.peak_equity, equity)
        self.session_peak_equity = max(self.session_peak_equity, equity)
# =============================================================================
        curve = self.equity_curve
        if curve and curve[-1][0] == ts:
            curve[-1] = (ts, equity)
        else:
            curve.append((ts, equity))
        if len(curve) > self.max_curve_points:
            # Thin the oldest half to every other point
            keep = curve[: len(curve) // 2 : 2] + curve[len(curve) // 2 :]
            self.equity_curve = keep

    def day_pnl(self, equity: float) -> float:
        if self.session_start_equity is None:
            return 0.0
        return equity - self.session_start_equity

    def drawdown_pct(self, equity: float) -> float:
        if self.peak_equity <= 0:
            return 0.0
        return max(0.0, (self.peak_equity - equity) / self.peak_equity * 100.0)

    # ---- entry metadata (risk unit for R-multiples) ----

    def note_stop(self, symbol: str, stop_loss: float | None) -> None:
        lot = self._lots.get(symbol.upper())
        if lot and stop_loss is not None and math.isfinite(float(stop_loss)) and float(stop_loss) > 0:
            lot.stop_loss = float(stop_loss)  # trailing updates allowed
            if lot.initial_risk_per_share is None:
                # Set ONCE per lot: ratcheted stops must not rewrite the
                # original 1R unit (R multiples inflated as stop tightened).
                # Wrong-side/equal stop is not initial risk: deriving
                # max(1e-4, abs) fabricated huge R multiples.
                _d = (lot.avg_price - float(stop_loss)) if lot.qty > 0 \
                    else (float(stop_loss) - lot.avg_price)
                if _d > 0:
                    lot.initial_risk_per_share = _d

    def note_trail_high(self, symbol: str, price: float) -> None:
        lot = self._lots.get(symbol.upper())
        if lot is not None and price and math.isfinite(float(price)):
            if lot.trail_high is None:
                lot.trail_high = float(price)
            elif lot.qty > 0:
                lot.trail_high = max(lot.trail_high, float(price))
            else:
                lot.trail_high = min(lot.trail_high, float(price))

    def note_telemetry(self, symbol: str, telemetry: dict) -> None:
        lot = self._lots.get(symbol.upper())
        if lot is not None and telemetry:
            if not hasattr(lot, "telemetry") or lot.telemetry is None:
                lot.telemetry = {}
            lot.telemetry.update({k: v for k, v in telemetry.items() if v is not None})

    def update_excursion(self, symbol: str, cur_r: float) -> None:
        lot = self._lots.get(symbol.upper())
        if lot is not None and cur_r is not None and math.isfinite(float(cur_r)):
            lot.peak_r = max(getattr(lot, "peak_r", 0.0) or 0.0, cur_r)
            lot.mae_r = min(getattr(lot, "mae_r", 0.0) or 0.0, cur_r)

    def update_peak_r(self, symbol: str, peak_r: float) -> None:
        """Update intra-trade peak R-multiple on active open lot (P1-14)."""
        lot = self._lots.get(symbol.upper())
        if lot is not None and peak_r is not None and math.isfinite(float(peak_r)) and peak_r > getattr(lot, "peak_r", 0.0):
            lot.peak_r = peak_r

    # ---- fills ----

    last_close_execution: TradeRecord | None = field(default=None, init=False, repr=False)

    def has_lot(self, symbol: str) -> bool:
        """True when the ledger holds an open position in `symbol`."""
        lot = self._lots.get(symbol.upper())
        return lot is not None and abs(lot.qty) > 1e-9

    def on_fill(self, fill: Fill) -> TradeRecord | None:
        """Apply a fill and return the ledger record for any closed quantity."""
        self.last_close_execution = None
        if not fill.qty or not math.isfinite(float(fill.qty)) or float(fill.qty) < 0 \
                or not fill.price or not math.isfinite(float(fill.price)) \
                or float(fill.price) <= 0:
            return None  # zero/negative/NaN fill must not open or flip a lot
        if not math.isfinite(float(fill.commission or 0.0)) or float(fill.commission or 0.0) < 0:
            fill.commission = 0.0
        symbol = fill.symbol.upper()
        signed = fill.qty if fill.side == OrderSide.BUY else -fill.qty
        lot = self._lots.get(symbol)

        if lot is None or abs(lot.qty) < 1e-9:
            self._lots[symbol] = _OpenLot(
                # [MODIFIED 2026-12-09]: Carry opening fees with the shares.
                # qty=signed, avg_price=fill.price, entry_ts=fill.ts, strategy=fill.strategy
                qty=signed, avg_price=fill.price, entry_ts=fill.ts, strategy=fill.strategy,
                entry_commission=fill.commission, entry_order_id=fill.order_id,
                initial_qty=signed, trail_high=float(fill.price),
            )
            return None

        if (lot.qty > 0) == (signed > 0):  # add: preserve risk/telemetry state
            total = lot.qty + signed
            if abs(total) < 1e-9:
                return None
            lot.avg_price = (lot.avg_price * lot.qty + fill.price * signed) / total
            lot.qty = total
            lot.initial_qty = (lot.initial_qty + signed) if lot.initial_qty is not None else total
            self.note_trail_high(symbol, float(fill.price))
            lot.entry_commission += fill.commission
            return None

        # Opposite-direction fill: close (part of) the round trip
        closed_qty = min(abs(lot.qty), abs(signed))
        direction = 1.0 if lot.qty > 0 else -1.0
        # [MODIFIED 2026-12-09]: The old calculation deducted only
        # the closing fee even though cash also paid entry fees. Allocate
        # both fees by the shares closed; a reversal carries its remaining
        # fee into the new lot. Zero-commission fills are unchanged.
        # pnl = (fill.price - lot.avg_price) * closed_qty * direction - fill.commission
        entry_fee = lot.entry_commission * (closed_qty / abs(lot.qty))
        exit_fee = fill.commission * (closed_qty / abs(signed))
        pnl = (fill.price - lot.avg_price) * closed_qty * direction - entry_fee - exit_fee
        basis = lot.avg_price * closed_qty
        r_multiple = None
        if lot.initial_risk_per_share:
            r_multiple = round(pnl / (lot.initial_risk_per_share * closed_qty), 2)

        # =============================================================================
        # [MODIFIED 2026-10-11]: Populate initial_risk_per_share in TradeRecord
        # ORIGINAL INTENT: TradeRecord was created without initial_risk_per_share.
        # REASON FOR CHANGE: Persist immutable initial risk per share so historical trades
        # accurately reflect intended risk for post-trade analysis.
        # SAFE ROLLBACK: Original TradeRecord creation preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # trade = TradeRecord(
        #     symbol=symbol,
        #     side="long" if direction > 0 else "short",
        #     qty=closed_qty,
        #     entry_price=round(lot.avg_price, 4),
        #     exit_price=round(fill.price, 4),
        #     entry_at=lot.entry_ts,
        #     exit_at=fill.ts,
        #     pnl=round(pnl, 2),
        #     pnl_pct=round(pnl / basis * 100.0, 3) if basis else 0.0,
        #     r_multiple=r_multiple,
        #     strategy=lot.strategy,
        #     exit_reason=fill.reason or f"broker_exit_unattributed:{fill.side.value}",
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-12-19]: Pass Entry-Feature Telemetry Directly Into TradeRecord
        # ORIGINAL INTENT: Passed vol_z/ext_vwap_atr/features/decay only via object.__setattr__
        # with an outdated comment claiming TradeRecord lacked those fields.
        # REASON FOR CHANGE: TradeRecord declares all 4 fields in domain.py:305-308; passing
        # them directly ensures Pydantic validation and model_dump(mode="json") persist them
        # cleanly into data/alphadesk.db on every closed trade.
        # SAFE ROLLBACK: Restore previous TradeRecord(...) block below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # trade = TradeRecord(
        #     symbol=symbol,
        #     side="long" if direction > 0 else "short",
        #     qty=closed_qty,
        #     entry_price=round(lot.avg_price, 4),
        #     exit_price=round(fill.price, 4),
        #     entry_at=lot.entry_ts,
        #     exit_at=fill.ts,
        #     pnl=round(pnl, 2),
        #     pnl_pct=round(pnl / basis * 100.0, 3) if basis else 0.0,
        #     r_multiple=r_multiple,
        #     initial_risk_per_share=round(lot.initial_risk_per_share, 4) if lot.initial_risk_per_share else None,
        #     peak_r=round(lot.peak_r, 2) if getattr(lot, "peak_r", 0.0) else None,
        #     strategy=lot.strategy,
        #     exit_reason=fill.reason or f"broker_exit_unattributed:{fill.side.value}",
        #     ai_verdict=(getattr(lot, "telemetry", None) or {}).get("ai_verdict"),
        #     ai_confidence=(getattr(lot, "telemetry", None) or {}).get("ai_confidence"),
        #     ml_probability=(getattr(lot, "telemetry", None) or {}).get("ml_probability"),
        #     quality_multiplier=(getattr(lot, "telemetry", None) or {}).get("quality_multiplier"),
        #     eff_quality=(getattr(lot, "telemetry", None) or {}).get("eff_quality"),
        #     predicted_peak=(getattr(lot, "telemetry", None) or {}).get("predicted_peak"),
        #     mfe_r=round(lot.peak_r, 3) if lot.peak_r else None,
        #     mae_r=round(lot.mae_r, 3) if getattr(lot, "mae_r", 0.0) else None,
        #     capture_ratio=(round(r_multiple / lot.peak_r, 3)
        #                    if r_multiple is not None and lot.peak_r > 0.05 else None),
        #     exit_order_id=fill.order_id,
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        _tele_in = dict(getattr(lot, "telemetry", None) or {})
        trade = TradeRecord(
            symbol=symbol,
            side="long" if direction > 0 else "short",
            qty=closed_qty,
            entry_price=round(lot.avg_price, 4),
            exit_price=round(fill.price, 4),
            entry_at=lot.entry_ts,
            exit_at=fill.ts,
            pnl=round(pnl, 2),
            pnl_pct=round(pnl / basis * 100.0, 3) if basis else 0.0,
            r_multiple=r_multiple,
            initial_risk_per_share=round(lot.initial_risk_per_share, 4) if lot.initial_risk_per_share else None,
            peak_r=round(lot.peak_r, 2) if getattr(lot, "peak_r", 0.0) else None,
            strategy=lot.strategy,
            exit_reason=fill.reason or f"broker_exit_unattributed:{fill.side.value}",
            ai_verdict=_tele_in.get("ai_verdict"),
            ai_confidence=_tele_in.get("ai_confidence"),
            ml_probability=_tele_in.get("ml_probability"),
            quality_multiplier=_tele_in.get("quality_multiplier"),
            eff_quality=_tele_in.get("eff_quality"),
            predicted_peak=_tele_in.get("predicted_peak"),
            vol_z=_tele_in.get("vol_z"),
            ext_vwap_atr=_tele_in.get("ext_vwap_atr"),
            features=dict(_tele_in.get("features") or {}),
            decay=_tele_in.get("decay"),
            mfe_r=round(lot.peak_r, 3) if lot.peak_r else None,
            mae_r=round(lot.mae_r, 3) if getattr(lot, "mae_r", 0.0) else None,
            capture_ratio=(round(r_multiple / lot.peak_r, 3)
                           if r_multiple is not None and lot.peak_r > 0.05 else None),
            exit_order_id=fill.order_id,
        )
        # =============================================================================
        # =============================================================================

        # [MODIFIED 2026-12-09]: Save the incremental close before merging.
        # Risk checks need this fill alone; the returned ledger record may
        # include realized amounts from fills they have already processed.
        _remainder_pre = lot.qty + signed
        _episode_done = abs(_remainder_pre) < 1e-9 or (_remainder_pre > 0) != (lot.qty > 0)
        # Carry entry features (vol_z/ext/features/decay) to learning loops.
        # TradeRecord has no such fields (domain-owned); object.__setattr__
        # keeps them in-memory for normalize_trade without schema change.
        _tele = dict(getattr(lot, "telemetry", None) or {})
        for _obj in (trade,):
            try:
                object.__setattr__(_obj, "features", dict(_tele.get("features") or {}))
                object.__setattr__(_obj, "vol_z", _tele.get("vol_z"))
                object.__setattr__(_obj, "ext_vwap_atr", _tele.get("ext_vwap_atr"))
                object.__setattr__(_obj, "decay", _tele.get("decay"))
                object.__setattr__(_obj, "episode_complete", _episode_done)
                object.__setattr__(_obj, "partial_exit_hit",
                                   bool(lot.partial_exit_hit or not _episode_done))
            except Exception:
                pass
        self.last_close_execution = trade.model_copy()
        try:
            object.__setattr__(self.last_close_execution, "features", dict(_tele.get("features") or {}))
            object.__setattr__(self.last_close_execution, "vol_z", _tele.get("vol_z"))
            object.__setattr__(self.last_close_execution, "ext_vwap_atr", _tele.get("ext_vwap_atr"))
            object.__setattr__(self.last_close_execution, "decay", _tele.get("decay"))
            object.__setattr__(self.last_close_execution, "episode_complete", _episode_done)
        except Exception:
            pass

        # [MODIFIED 2026-12-09]: Keep rapid partial-fill consolidation,
        # but separate broker orders and position lots. Matching only the
        # symbol, price and time window also grouped independent closes.
        # Previous gate preserved below:
        # if (
        #     self.trades
        #     and self.trades[-1].symbol == symbol
        if (
            self.trades
            and trade.exit_order_id
            and self.trades[-1].exit_order_id == trade.exit_order_id
            and self.trades[-1].entry_at == trade.entry_at
            and self.trades[-1].symbol == symbol
            and self.trades[-1].side == trade.side
            and abs(self.trades[-1].exit_price - trade.exit_price) < 1e-4
            and abs((trade.exit_at - self.trades[-1].exit_at).total_seconds()) <= 5.0
            and self.trades[-1].exit_reason == trade.exit_reason
        ):
            prev = self.trades[-1]
            tot_qty = prev.qty + trade.qty
            tot_pnl = round(prev.pnl + trade.pnl, 2)
            tot_basis = lot.avg_price * tot_qty
            prev.qty = tot_qty
            prev.pnl = tot_pnl
            prev.pnl_pct = round(tot_pnl / tot_basis * 100.0, 3) if tot_basis else 0.0
            # =============================================================================
            # [MODIFIED 2026-10-11]: Preserve initial_risk_per_share on consolidated trade
            # ORIGINAL INTENT: Consolidated rapid partial fills updated r_multiple but left
            # initial_risk_per_share unset on the consolidated trade record.
            # REASON FOR CHANGE: Ensure consolidated trades preserve initial_risk_per_share.
            # SAFE ROLLBACK: Original r_multiple calculation preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if lot.initial_risk_per_share:
            #     prev.r_multiple = round(tot_pnl / (lot.initial_risk_per_share * tot_qty), 2)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if lot.initial_risk_per_share:
                prev.r_multiple = round(tot_pnl / (lot.initial_risk_per_share * tot_qty), 2)
                prev.initial_risk_per_share = round(lot.initial_risk_per_share, 4)
            prev.peak_r = max(prev.peak_r or 0.0, trade.peak_r or 0.0) if (prev.peak_r or trade.peak_r) else None
            # =============================================================================
            prev.exit_at = trade.exit_at
            trade = prev
        else:
            self.trades.append(trade)
        # Day trade = one completed same-day round-trip EPISODE (PDT
        # definition), not one per partial leg / consolidated fill.
        if _episode_done and trade.entry_at.date() == trade.exit_at.date():
            self.day_trades_today += 1

        self.realized_pnl += pnl
        self.day_realized_pnl += pnl

        remainder = lot.qty + signed
        if abs(remainder) < 1e-9:
            del self._lots[symbol]
        elif (remainder > 0) == (lot.qty > 0):
            lot.qty = remainder  # partial close keeps basis/risk/telemetry
            lot.partial_exit_hit = True
            lot.entry_commission -= entry_fee
        else:
            # Flip: remainder opens a fresh lot; initialise (not lose)
            # initial_qty/trail watermark, carry telemetry forward.
            self._lots[symbol] = _OpenLot(
                qty=remainder, avg_price=fill.price, entry_ts=fill.ts, strategy=fill.strategy,
                entry_commission=fill.commission - exit_fee, entry_order_id=fill.order_id,
                initial_qty=remainder, trail_high=float(fill.price),
                telemetry=dict(getattr(lot, "telemetry", None) or {}),
            )
        applog.info(
            "portfolio",
            f"Closed {trade.side} {symbol} {closed_qty:g} @ {fill.price:.2f} -> "
            f"P&L {pnl:+.2f} ({fill.reason or 'exit'})",
        )
        return trade

    # ---- summaries ----

    def stats(self) -> dict:
        wins = [t for t in self.trades if t.pnl > 0]
        losses = [t for t in self.trades if t.pnl <= 0]
        gross_win = sum(t.pnl for t in wins)
        gross_loss = abs(sum(t.pnl for t in losses))
        return {
            "total_trades": len(self.trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(self.trades) * 100.0, 1) if self.trades else 0.0,
            "gross_profit": round(gross_win, 2),
            "gross_loss": round(gross_loss, 2),
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
            "realized_pnl": round(self.realized_pnl, 2),
            "day_realized_pnl": round(self.day_realized_pnl, 2),
            "avg_win": round(gross_win / len(wins), 2) if wins else 0.0,
            "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
            "day_trades_today": self.day_trades_today,
        }
